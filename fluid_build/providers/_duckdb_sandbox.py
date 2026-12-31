# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The one way the engine opens DuckDB: every connection is sandboxed.

A contract carries SQL (``builds[].properties.sql``, stage SQL, quality
predicates, masking checks) and DuckDB runs it with the privileges of the
process. Unconfined, that SQL reads any file the process can:
``read_csv('/etc/passwd')``, ``read_text('~/.aws/credentials')``, ``glob('/')``,
``ATTACH`` of another database, ``COPY ... TO`` anywhere, an ``https://`` URL.
A service that runs a user's contract would hand that user its host.

:func:`secure_duckdb_connect` applies DuckDB's own sandbox, in the order the
DuckDB docs give ("Securing DuckDB", introduced in 1.2):

1. connect (the database file itself is opened here, before any restriction,
   and needs no grant of its own);
2. ``allow_persistent_secrets = false`` and ``allow_community_extensions =
   false``, then load what the call site needs: its extensions, and anything
   its ``before_lock`` callback sets up (an ``ATTACH`` of a declared source
   database, an object-store secret);
   With httpfs loaded, the S3 key settings DuckDB fills from the ``AWS_*`` variables are emptied
   before the lock (``SET GLOBAL``): the engine's own credentials are secrets, and a query can
   read a setting back;
3. ``autoinstall_known_extensions = false`` / ``autoload_known_extensions =
   false``, so a query cannot pull an extension in afterwards;
4. ``temp_directory`` (a directory this helper creates and owns, see below),
   ``home_directory`` (pinned to ``$HOME``, see below), then
   ``allowed_directories`` and ``allowed_paths``: what the call site declares
   it reads or writes, plus -- only when it declared a remote prefix, and only
   when the pin below lands -- a private copy of the host CA bundle DuckDB's TLS
   needs (:func:`_private_ca_bundle`), with ``ca_cert_file`` pinned to that copy
   (``SET GLOBAL``, so a ``con.cursor()`` inherits it);
5. ``enable_external_access = false``;
6. ``lock_configuration = true``, so the SQL cannot ``SET`` any of it back,
   then a read-back that the grants are the ones the call site asked for.

Each setting is a ``SET`` statement on the connection, not the ``config=`` dict:
the dict does not take the list-valued ``allowed_directories``.

What the sandbox can and cannot promise (and why the floor is DuckDB 1.5.0):

* ``allowed_directories`` arrived in DuckDB 1.2. Up to and including 1.4.3 it
  did not resolve ``./..`` before the allowlist check, so ``<dir>/./../x``
  escaped it. Through 1.4.x the check is lexical: a symlink inside an allowed
  directory reads its target anywhere on the host, and a relative path is
  refused outright. 1.5.0 resolves both (each reproduced on 1.4.3 / 1.4.4 and
  refused on 1.5.0; see ``tests/providers/test_duckdb_sandbox.py``).
  :data:`MIN_DUCKDB_VERSION` is therefore 1.5.0, and a connection refuses to
  open on anything older.
* DuckDB 1.5 and 2.x are supported (``duckdb>=1.5.0,<3``). A path a contract declares is
  confined here as it is opened too (:func:`_confine_as_opened`).
* The DuckDB 2.0 releases (2.0.0 and 2.0.1 so far) check a path against
  ``allowed_directories`` and ``allowed_paths`` with ``..`` folded by text, before the links in
  the path are followed, so a path built while the query runs can pass through a link and name
  a file outside the allowed folders (DuckDB #29765 changes this; no release carries it yet).
  On those releases a connection that grants local files logs
  ``duckdb_path_check_folds_dotdot`` once per run, or is refused when the operator sets
  ``FLUID_DUCKDB_PATH_CHECK=strict`` (:func:`_check_path_release`).
* A folder the connection may use is checked for links before the connection opens
  (:func:`_refuse_outward_links`). Each folder granted whole is listed without following
  links (and the directory of each single file granted, when the contract's SQL is about to
  run, in :func:`confine_connection_sql`); the connection is refused when a link inside leads to a directory outside every
  allowed folder, leads to a directory higher up than the link itself (a link must lead at
  least as many names down as it sits below its folder), or leads to nothing it can name.
  The folders above each allowed folder are listed too, and a link among their entries that
  leads outside to a place holding a path like the allowed folder's own is refused. A link
  to a file is not refused, and a link outside the folders the check lists is not
  followed. A folder that can be entered but not listed is
  refused. The listing reads directory entries only, never a file, and stops at
  :data:`LINK_WALK_MAX_ENTRIES_ENV` entries (:data:`LINK_WALK_DEFAULT_MAX_ENTRIES` by
  default). Contract SQL cannot create a
  link; one another process creates after the check is not looked for. A clean check
  stands for :data:`LINK_CHECK_MEMO_SECONDS` for the same allowed folders and files.
* A remote read needs the host's CA bundle, and from DuckDB 2.0 that read goes
  through the sandbox. duckdb/duckdb-httpfs#474 moved it inside DuckDB's file
  system (``CURLOPT_CAINFO_BLOB``, an in-memory store for httplib) where curl
  and OpenSSL used to open it themselves, bypassing ``allowed_paths``
  entirely. So on 1.5.x a remote read works with no CA grant, and on 2.0.0 the
  same read fails before a byte moves with ``Cannot read a CA certificate
  bundle``. Measured, not assumed:
  ``fluid init --discover s3://noaa-ghcn-pds/...`` emitted 8 columns on 1.5.6
  and exited 1 on 2.0.0, measured at ``5f2ec50b`` (and on clean ``7cf5471a``
  when the card was filed).
  What is granted is NOT the host store. A path in ``allowed_paths`` can be
  WRITTEN, so :func:`_ca_bundle_for_remote` only picks which store to copy and
  :func:`_private_ca_bundle` grants a 0400 copy the connection owns, with
  ``ca_cert_file`` pinned to it so DuckDB opens that copy and not its own probe
  result. Granting the store itself was the first version of this and it let
  contract SQL replace the host trust store wherever the process can write it.
  The copy's mode is a speed bump, not the barrier: measured, ``COPY TO`` with
  its default options writes a temporary file and renames it over the target, so
  0400 stops nothing once the containing DIRECTORY is writable by the SQL --
  which is why the grant is dropped outright when the copy would land inside a
  granted directory (``$TMPDIR`` pointed into the workspace, an ordinary CI or
  direnv setup). The barrier that holds is that the host store is never granted;
  the worst an attacker-chosen copy buys is the trust anchors of one connection
  whose remote locations the contract named anyway.
  No verification setting is touched: an expired and a self-signed certificate
  are refused on 1.5.6 and 2.0.0 alike, with and without
  ``enable_server_cert_verification``, which governs the httplib client while
  s3 and https go through curl. 1.5.6 exposes
  ``enable_curl_server_cert_verification`` (default true) and 2.0.0 no longer
  does; duckdb/duckdb-httpfs#378 proposes unifying them and is still open, so
  the behaviour above is what was measured rather than what upstream documents.
  Plain ``http://`` did not need the grant -- duckdb/duckdb-httpfs#499 made a
  failed bundle load non-fatal there, and 2.0.0 carries it -- but it gets one
  anyway, because the declared prefix is what the grant keys on and an http base
  URL that redirects to https still verifies (which is #499's own reason for
  loading the bundle on that path).
* DuckDB folds its ``temp_directory`` into ``allowed_directories``, and its
  default is relative: ``.tmp`` in the working directory, or ``<db>.tmp``
  beside a file database. Both sit where the contract's repository can place a
  symlink, so the engine creates and owns the spill directory instead
  (:func:`_own_spill_dir`), and :func:`_refuse_ungranted_dirs` reads the
  grants back under the lock to check that is all DuckDB took.
* duckdb/duckdb#26064 (open): ``~`` is expanded with ``$HOME`` by the check and
  with the ``home_directory`` setting by the open, so once the two differ they
  name different files and the check passes for one while the other is read.
  ``home_directory`` is therefore pinned to ``$HOME`` itself and locked: both
  expansions agree, and ``~/x`` is readable exactly when ``$HOME/x`` is
  allowed. A ``~`` in an allowlist entry is refused outright.
* DuckDB 1.5 does not resolve ``..`` inside a remote URL, so a remote prefix
  (``s3://bucket/data/``) bounds the bucket or host, not the path within it.
  Remote prefixes are granted only for a location the contract declares.
* A location the contract DECLARES (an input, an output, a source URI) is
  granted to its SQL, so a declaration is itself a request for access.
  :meth:`DuckDBAllowlist.with_declared` grants one only inside the roots its
  call site names (the contract's directory, its workspace, the run's scratch
  directory) or a directory the operator lists in ``FLUID_DUCKDB_ALLOWED_DIRS``
  (:data:`OPERATOR_DIRS_ENV`); a contract field cannot widen that. Both sides
  are compared after ``realpath``, because DuckDB realpaths allowlist entries
  too: an in-repo symlink to ``/`` would otherwise grant the host. A glob is
  granted as the directory above its first wildcard, which must itself resolve
  inside those roots: the contract could declare any file there anyway, and
  DuckDB expands a glob to files a grant-time listing would miss (dotfiles,
  files that land after the grant), then checks each one's realpath against
  the directory, so a matched symlink that leads out is refused at read time.
* ``COPY ... TO`` a local file that already exists writes ``tmp_<name>``
  beside it and renames that into place (DuckDB's ``USE_TMP_FILE``), so a
  call site that grants the file it writes as a single path also grants
  :func:`copy_tmp_path`, confined as the file is. Without it only the first
  write lands, unless a granted directory happens to hold both.
* A directory the engine grants by convention rather than by declaration
  (the local provider's ``./runtime``) sits in a working directory the
  contract's repository may supply, so it may be a symlink to ``$HOME``.
  :func:`unaliased_dir` grants it only where its name says it is, or inside
  the call site's roots.
* The contract's own directory is granted whole, and a contract can be saved
  anywhere: :func:`refuse_broad_root` refuses to open a connection for one
  that is ``$HOME``, a home directory, a system temp directory or ``/``
  (:func:`broad_root_reason`), unless the operator lists it in
  ``FLUID_DUCKDB_ALLOWED_DIRS``.
* The FLUID workspace a contract sits in (the nearest ancestor holding
  ``fluid.workspace.yaml``) is granted so that products can read their
  siblings' files, but that file can sit anywhere above the contract.
  :func:`workspace_grant` does not grant a workspace root that is one of those
  broad directories, nor one above the version-control repository the
  contract is in (``~/src`` holding several clones): the call site then runs
  without it. A workspace with no repository between it and the contract is
  one trust domain: every directory in it may read every other.
* Autoloading is off, so a function from an extension the call site did not
  load (``sqlite_scan``, ``read_xlsx``, ``ST_Read``, ``delta_scan``,
  ``iceberg_scan``) is not in the catalog. :func:`is_sandbox_refusal` treats
  that error as a refusal.
* A database scanner the call site loads widens what SQL on that connection
  reaches, and how far depends on the DuckDB version (each case replayed on
  1.5.0, 1.5.6 and 2.0.0). Through 1.5, once ``postgres`` is loaded,
  ``postgres_scan(dsn, ...)`` connects to any host the process can reach, and
  once ``sqlite`` is loaded, ``sqlite_scan`` / ``ATTACH ... (TYPE sqlite)`` open
  any SQLite file it can read, whatever the allowlist says. DuckDB 2.0 has no
  ``postgres_scan``, and refuses a SQLite file outside the allowlist as it
  refuses any other read. On both, an ``ATTACH`` of a postgres or mysql
  database after the lock is refused, so ``postgres_query`` / ``mysql_query``
  reach only what the engine attached before it. Only the engine's own SQL runs
  on a connection that loads a scanner, directly; contract SQL never does, and
  :func:`confine_connection_sql`, the check SQL from a contract passes before it
  runs, refuses any SQL on one, or on a cursor of one.
* DuckDB shares one database instance per file per process, and the lock is
  instance-wide: a second connection to a file database that is already open
  cannot be sandboxed, and is refused with :class:`DuckDBSandboxError`. Each
  call site closes its connection before the next opens the same file, and
  :func:`_open_lock` serialises the open so that refusal is deterministic
  rather than the outcome of a race.
* ``lock_configuration`` does not hold on DuckDB 1.5.x for the logging
  settings reached as a TABLE FUNCTION. ``SET enable_logging = true`` is
  refused as it should be, but ``SELECT * FROM enable_logging(...)`` is
  accepted, and the sandbox's own path refusal is then thrown from DuckDB's
  logger write path as an uncaught C++ exception that aborts the process
  (SIGABRT, return code 134; reproduced on 1.5.1 and 1.5.6, refused cleanly on
  2.0.0). With ``storage='file'`` and no path the process aborts at exit. It
  widens no grant -- the failure is availability, not confidentiality -- and the
  engine's own SQL never spells it. No connection setting can take back what
  the lock does not hold, so the gates that admit caller-supplied SQL refuse it
  by name: ``compile_free_form_sql`` (the MCP output port's ``query_sql``),
  ``validate_sql_expression_allowlist`` and ``guard_against_injection_markers``
  refuse ``enable_logging``, ``disable_logging``, ``truncate_duckdb_logs``,
  ``duckdb_logs`` and ``duckdb_logs_parsed`` (any case, as a call or a
  table, quoted or schema-qualified; ``DUCKDB_LOGGING_NAMES`` in
  ``_sql_safety``). A statement those gates cannot read is refused too. A
  caller that runs SQL on a connection from here without one of those gates
  has no such protection.
* The DuckDB docs call these settings defense-in-depth, "not a substitute for
  proper sandboxing": a multi-tenant host still runs each contract in its own
  container.

References:
    https://duckdb.org/docs/current/operations_manual/securing_duckdb/overview.html
    https://github.com/duckdb/duckdb/issues/26064
    https://github.com/bordumb/dataing/pull/176 (the 1.4.3 ``./..`` escape)
    https://github.com/duckdb/duckdb/blob/v1.4.4/src/main/config.cpp
        (``DBConfig::CanAccessFile``: the 1.4 check is lexical)
"""

from __future__ import annotations

import contextlib
import errno
import logging
import os
import re
import shutil
import stat
import sys
import tempfile
import threading
import time
import unicodedata
import weakref
from dataclasses import dataclass
from pathlib import Path
from typing import (
    TYPE_CHECKING,
    Any,
    Callable,
    Dict,
    FrozenSet,
    Iterable,
    Iterator,
    List,
    Mapping,
    NamedTuple,
    Optional,
    Sequence,
    Set,
    Tuple,
    Union,
)

from fluid_build._errors import FluidUserError, doc_url, spell, user_error_text
from fluid_build.util.location_scheme import lower_scheme

from ._duckdb_compat import first_row, storage_compat_config
from ._sql_safety import (
    DUCKDB_LOG_RELATIONS,
    DUCKDB_REFUSED_FUNCTIONS,
    DUCKDB_SETTING_READERS,
    DUCKDB_SETTING_RELATIONS,
    INERT_MARK,
    names_duckdb_setting_reader,
    names_refused_duckdb_function,
    quote_ansi_string_literal,
    show_opens_a_query,
    validate_ident,
)

_log = logging.getLogger(__name__)

if TYPE_CHECKING:  # pragma: no cover - typing only
    import duckdb

PathLike = Union[str, "os.PathLike[str]"]

#: Oldest DuckDB whose ``allowed_directories`` resolves ``./..`` and symlinks.
MIN_DUCKDB_VERSION: Tuple[int, int, int] = (1, 5, 0)

#: The first DuckDB major that is not supported yet: forge-cli has not been run on it.
UNSUPPORTED_FROM_DUCKDB_VERSION: Tuple[int, int, int] = (3, 0, 0)

#: The install spec for the supported range, as every install hint names it.
SUPPORTED_DUCKDB_SPEC = "duckdb>=1.5,<3"

#: Operator-only widening: directories (``os.pathsep``-separated) where a
#: contract may also declare inputs and outputs. An environment variable, not a
#: contract field, so the author of the contract cannot set it.
OPERATOR_DIRS_ENV = "FLUID_DUCKDB_ALLOWED_DIRS"

#: Operator-only: the most directory entries one connection's check for links may read
#: (:func:`_refuse_outward_links`). An environment variable, not a contract field.
LINK_WALK_MAX_ENTRIES_ENV = "FLUID_DUCKDB_LINK_WALK_MAX_ENTRIES"

#: The default for :data:`LINK_WALK_MAX_ENTRIES_ENV`: a few seconds of listing.
LINK_WALK_DEFAULT_MAX_ENTRIES = 250_000

#: The default of the same variable for the check of a whole repository for names with a backslash
#: (:func:`_refuse_backslash_names`), which looks at names only: about
#: 5 seconds of listing on a laptop (measured: 250,000 entries in 2.5 s, 500,000 in 5 to 7 s).
NAME_WALK_DEFAULT_MAX_ENTRIES = 400_000

#: The DuckDB releases that check a path against ``allowed_directories`` and ``allowed_paths``
#: with ``..`` folded before the links in the path are followed: the 2.0 releases (2.0.0 and
#: 2.0.1 so far). DuckDB #29765 changes this; it has been on DuckDB's main branch since
#: 2026-12-03, and no release carries it yet. Releases from 2.1.0 on, the next minor release
#: that comes from that branch, are taken to carry it.
FOLDS_DOTDOT_FROM: Tuple[int, int, int] = (2, 0, 0)
FOLDS_DOTDOT_UNTIL: Tuple[int, int, int] = (2, 1, 0)

#: Operator-only: what a connection that grants local files does on those releases.
#: ``warn`` (the default) logs once per run, ``strict`` refuses the connection. An
#: environment variable, not a contract field, and a project ``.env`` cannot set it.
PATH_CHECK_ENV = "FLUID_DUCKDB_PATH_CHECK"

_PATH_CHECK_MODES = ("warn", "strict")
#: The DuckDB releases this run has warned about: the warning is given once per run.
_PATH_CHECK_WARNED: set = set()

#: How long a clean check for links stands for the next connection on the same allowed
#: folders and files, in seconds. A run opens several connections on one set (``fluid apply``
#: opens seven), and a long-lived process must not trust a folder for long.
LINK_CHECK_MEMO_SECONDS = 15.0

_GLOB_CHARS = frozenset("*?[")
_REMOTE_RE = re.compile(
    r"^(?P<scheme>[a-z][a-z0-9+.-]*)://(?P<host>[^/?#]+)(?P<path>/[^?#]*)?$", re.IGNORECASE
)
_REMOTE_SCHEMES = frozenset(
    {"s3", "s3a", "s3n", "gs", "gcs", "r2", "azure", "az", "abfss", "http", "https", "hf"}
)


@dataclass
class DuckDBSandboxError(FluidUserError):
    """A DuckDB connection could not be opened inside the sandbox."""

    code: str = "DuckDBSandboxError"


def _sandbox_error(what: str, why: str, fix: str) -> DuckDBSandboxError:
    return DuckDBSandboxError(what=what, why=why, fix=fix, doc=doc_url())


def is_remote_location(location: str) -> bool:
    """Whether ``location`` is a URL DuckDB reads through an extension."""
    match = _REMOTE_RE.match(str(location))
    return bool(match and match.group("scheme").lower() in _REMOTE_SCHEMES)


def _first_glob(location: str, start: int = 0) -> Optional[int]:
    return next(
        (i for i in range(start, len(location)) if location[i] in _GLOB_CHARS),
        None,
    )


def _static_prefix(location: str) -> Tuple[str, bool]:
    """``location`` cut before its first glob segment, and whether it had one.

    Either separator ends a segment, so a Windows path globs as a POSIX one.
    """
    first = _first_glob(location)
    if first is None:
        return location, False
    cut = max(location.rfind("/", 0, first), location.rfind("\\", 0, first))
    if cut < 0:
        return ".", True  # a relative glob in the working directory
    return location[:cut] or location[: cut + 1], True


@dataclass(frozen=True)
class DuckDBAllowlist:
    """What one DuckDB connection may read and write, and nothing else.

    ``dirs`` are directories (everything below them), ``paths`` single files,
    ``remote_prefixes`` URL prefixes such as ``s3://bucket/landing/``. Build one
    with :meth:`none` and the ``with_*`` methods; every call site names its own.
    """

    dirs: Tuple[str, ...] = ()
    paths: Tuple[str, ...] = ()
    remote_prefixes: Tuple[str, ...] = ()

    @classmethod
    def none(cls) -> "DuckDBAllowlist":
        """No file or network access at all: in-memory work only."""
        return cls()

    def with_dirs(self, *dirs: Optional[PathLike]) -> "DuckDBAllowlist":
        """Also allow everything under each directory in ``dirs`` (``None`` skipped)."""
        added = _new(self.dirs, (d for d in dirs if d is not None and str(d) != ""), _local)
        return DuckDBAllowlist(self.dirs + added, self.paths, self.remote_prefixes)

    def with_paths(self, *paths: Optional[PathLike]) -> "DuckDBAllowlist":
        """Also allow each single file in ``paths`` (``None`` skipped)."""
        added = _new(self.paths, (p for p in paths if p is not None and str(p) != ""), _local)
        return DuckDBAllowlist(self.dirs, self.paths + added, self.remote_prefixes)

    def with_remote(self, *prefixes: Optional[str]) -> "DuckDBAllowlist":
        """Also allow each URL prefix (``s3://bucket/``, ``https://host/data/``)."""
        added = _new(self.remote_prefixes, (p for p in prefixes if p), _remote)
        return DuckDBAllowlist(self.dirs, self.paths, self.remote_prefixes + added)

    def with_locations(
        self, *locations: Optional[PathLike], base: Optional[PathLike] = None
    ) -> "DuckDBAllowlist":
        """Also allow each location a contract DECLARES it reads or writes.

        For a location the operator names (a ``fluid discover`` argument); a
        location a CONTRACT declares goes through :meth:`with_declared`, which
        also confines it. A URL grants its directory prefix (cut before any
        glob); a local glob grants the directory above its first wildcard; an
        existing directory grants itself; anything else grants that one file.
        A leading ``~`` is expanded as DuckDB expands it, and a relative local
        path is resolved against ``base`` (else the working directory, where
        DuckDB would resolve it).
        """
        out = self
        for location in locations:
            if location is None or str(location) == "":
                continue
            raw = os.fspath(location)
            if is_remote_location(raw):
                # One spelling of the scheme, as the writers hand it on (``lower_scheme``).
                prefix, globbed = _static_prefix(lower_scheme(raw))
                match = _REMOTE_RE.match(prefix)
                if match and not (match.group("path") or "").strip("/"):
                    # a bare bucket or host: the whole of it
                    prefix = f"{match.group('scheme')}://{match.group('host')}/"
                elif globbed:
                    prefix = prefix.rstrip("/") + "/"
                elif not prefix.endswith("/"):
                    prefix = prefix.rsplit("/", 1)[0] + "/"
                out = out.with_remote(prefix)
                continue
            out = out._with_local(_absolute(raw, base), roots=None, declared=raw)
        return out

    def with_declared(
        self,
        *locations: Optional[PathLike],
        within: Iterable[Optional[PathLike]],
        base: Optional[PathLike] = None,
    ) -> "DuckDBAllowlist":
        """Also allow each location a CONTRACT declares, inside ``within`` only.

        A declared input or output is granted to the contract's SQL, so the
        declaration must not be a way to read the host: each local location
        must resolve (``realpath``, as DuckDB resolves allowlist entries) inside
        one of ``within`` (the call site's own roots, such as the contract's
        directory and its workspace) or a directory the operator lists in
        ``FLUID_DUCKDB_ALLOWED_DIRS``; anything else raises
        :class:`DuckDBSandboxError`. A glob is granted as the directory above
        its first wildcard, which must resolve inside those roots: everything
        in it is declarable already, and DuckDB refuses a matched symlink that
        leads out of it. A relative path is resolved against ``base``, else
        the working directory, which is where DuckDB opens it. The grant is the
        ``realpath`` of the path as written (a glob: of the directory above its
        first wildcard), which is where DuckDB opens it. Text that cannot be
        read as a path (an unknown ``~user``, a NUL character, a name too long
        for the file system) raises :class:`DuckDBSandboxError`, and so does a path with a
        backslash on macOS and Linux (:func:`_refuse_declared_backslash`).
        A URL is granted as :meth:`with_locations` grants it.
        """
        roots = _confinement_roots(within)
        out = self
        for location in locations:
            if location is None or str(location) == "":
                continue
            raw = os.fspath(location)
            if is_remote_location(raw):
                out = out.with_locations(raw)
                continue
            _refuse_declared_backslash(raw)
            with _readable_as_a_path(raw):
                _refuse_dot_dot_after_wildcard(raw)
                written = _as_written(raw, base)
                # Both the lexical path and the one the file system opens must be inside.
                _confine(_local_glob_prefix(os.path.normpath(written))[0], roots, raw)
                _confine_as_opened(written, roots, raw)
                _look_at(os.path.realpath(written))
                # The grant is where the path opens as written: a link followed by ``..``
                # goes up from where the link leads, not from the link's name.
                out = out._with_local(written, roots=roots, declared=raw)
        return out

    def with_one_file(
        self, path: PathLike, *, within: Iterable[Optional[PathLike]]
    ) -> "DuckDBAllowlist":
        """Also allow the one file a contract declares at ``path``, inside ``within`` as
        :meth:`with_declared`, for a read of that file alone. DuckDB takes ``*``, ``?`` and ``[``
        in a path for a pattern first and opens the path as it is when nothing matches. Only the
        file is granted, not its directory, so a file the pattern matches instead is refused."""
        if _first_glob(os.fspath(path)) is None:
            return self.with_declared(path, within=within)
        return self.with_paths(confine_declared(path, within=within))

    def _with_local(
        self, path: str, *, roots: Optional[Tuple[str, ...]], declared: str
    ) -> "DuckDBAllowlist":
        """Grant one absolute local ``path``; with ``roots``, only inside them."""
        prefix, globbed = _local_glob_prefix(path)
        if roots is not None:
            _confine(prefix, roots, declared)
            prefix = os.path.realpath(prefix)
        if globbed or Path(prefix).is_dir():
            # A glob grants the directory above its first wildcard, not the
            # files a listing finds now: DuckDB's own expansion includes
            # dotfiles (``._x.csv``) and files that land after the grant, and
            # checks every one, so a grant of only today's matches fails the
            # whole read. With ``roots``, that directory is confined (above),
            # and DuckDB refuses a file in it whose realpath leads out.
            return self.with_dirs(prefix)
        return self.with_paths(prefix)


def _local_glob_prefix(path: str) -> Tuple[str, bool]:
    """Absolute local ``path`` cut before its first glob segment, and whether it had one.

    A directory that exists under its literal name is a directory, not a
    pattern: ``Proj [old]`` in a contract's directory, the working directory
    or ``$HOME`` is where the contract lives, and the callers join it in
    before this sees the path. Cut there, ``customers.csv`` would be confined
    (and refused) as the directory above the project. DuckDB matches such a
    component as a pattern first and opens it literally when nothing matches;
    a sibling the pattern does match (``Proj o``) is not granted, so that read
    is refused rather than widened. The last component stays a pattern even
    when a file has that literal name: DuckDB reads its matches (``a1.csv``
    for ``a[1].csv``), and the directory granted holds both.
    """
    start = 0
    while True:
        first = _first_glob(path, start)
        if first is None:
            return path, False
        end = min(
            (i for i in (path.find("/", first), path.find("\\", first)) if i >= 0),
            default=-1,
        )
        if end < 0 or not os.path.lexists(path[:end]):
            cut = max(path.rfind("/", 0, first), path.rfind("\\", 0, first))
            if cut < 0:
                return ".", True
            return path[:cut] or path[: cut + 1], True
        start = end


def _as_written(raw: str, base: Optional[PathLike]) -> str:
    """``raw`` with ``~`` expanded as DuckDB expands it, made absolute at ``base``."""
    # '~' as DuckDB itself would expand it (home_directory is $HOME).
    path = Path(raw).expanduser()
    if not path.is_absolute():
        path = Path(base if base is not None else os.getcwd()) / path
    return str(path)


def _has_backslash(path: str) -> bool:
    """Whether ``path`` is one that forge gives DuckDB nowhere: one with a backslash, on macOS and
    Linux. There it is a letter of a name, and DuckDB 2 takes it for the separator of folders, so
    a path with one is two files: the one that forge checks, and the one that DuckDB opens."""
    return not _ON_WINDOWS and "\\" in path


def _refuse_declared_backslash(declared: str) -> None:
    """Refuse a declared path with a backslash, from its text alone, before anything is looked up."""
    if _has_backslash(declared):
        raise _sandbox_error(
            what=f"The contract declares {declared!r}: write the path with '/', not a backslash",
            why="On macOS and Linux a backslash is a letter of a name. DuckDB 2 takes it for the "
            "separator of folders, so it would open another file than the one that is checked.",
            fix="Write the path with '/': it works on Windows too. A folder with a backslash in "
            "its own name has to be renamed.",
        )


def refuse_backslash(path: PathLike) -> None:
    """Refuse a local file that DuckDB is about to open, by a grant, ``connect`` or ``ATTACH``,
    when its path has a backslash, or the one that a link in it leads to. Not on Windows, where it
    is the separator for forge as well, and not for an in-memory database."""
    raw = os.fspath(path)
    if raw == "" or raw.startswith(":memory:"):
        return
    full = os.path.abspath(raw)  # folds "..", so the text is looked at as well
    if any(map(_has_backslash, (raw, full, os.path.realpath(raw)))):
        raise _sandbox_error(
            what=f"The path {full!r} has a backslash in it, or leads to one that has",
            why="On macOS and Linux a backslash is a letter of a name. DuckDB 2 takes it for the "
            "separator of folders, so it would open another file than the one that is named.",
            fix="Rename the folder (or the file) without the backslash. Where it only stands between "
            "two folders, write '/' instead.",
        )


def _unreadable_declaration(declared: str) -> DuckDBSandboxError:
    shown = declared if len(declared) <= 200 else declared[:200] + "..."
    return _sandbox_error(
        what=f"The contract declares {shown!r}, which cannot be read as a path",
        why="The text names no file the engine can open (an unknown user after '~', a NUL "
        "character, or a name too long for the file system).",
        fix="Declare a path the file system can open.",
    )


def _look_at(real: str) -> None:
    """``os.lstat(real)``, so that a name the file system cannot hold raises ``OSError``.

    ``realpath`` swallows such a name (one too long, a link loop in a parent), and
    ``Path.is_dir`` raises for it on some Python versions and answers ``False`` on others, so
    neither tells. :func:`_readable_as_a_path` turns what this raises into the one refusal.
    A path that is not there yet, or not listable here, is still a path.
    """
    with contextlib.suppress(FileNotFoundError, NotADirectoryError, PermissionError):
        os.lstat(real)


@contextlib.contextmanager
def _readable_as_a_path(declared: str) -> Iterator[None]:
    """Turn what the file system or ``~`` expansion raises for ``declared`` into one refusal."""
    try:
        yield
    except DuckDBSandboxError:
        raise
    except (OSError, ValueError, RuntimeError):
        raise _unreadable_declaration(declared) from None


def _absolute(raw: str, base: Optional[PathLike]) -> str:
    """:func:`_as_written`, normalised."""
    # Lexically normalised first, so '<root>/*/../../etc/x' is confined as the
    # '/etc/x' it names rather than as the '<root>' its glob prefix suggests.
    return os.path.normpath(_as_written(raw, base))


def _dot_dot_after_wildcard(declared: str) -> bool:
    """Whether the declared text has a ``..`` segment after a segment with a glob character.

    Reads the text only: what a wildcard matches, or whether a directory it could be is there,
    never decides it.
    """
    segments = re.split(r"[/\\]", declared)
    first = next((i for i, seg in enumerate(segments) if _GLOB_CHARS.intersection(seg)), None)
    return first is not None and ".." in segments[first + 1 :]


def _dot_dot_refusal(declared: str) -> DuckDBSandboxError:
    return _sandbox_error(
        what=f"The contract declares {declared!r}, with a '..' after a wildcard",
        why="What the wildcard matches decides where the '..' goes, so the path names no "
        "place that can be checked.",
        fix="Write the path without '..' after the wildcard.",
    )


def _refuse_dot_dot_after_wildcard(declared: str) -> None:
    """Raise for a ``..`` after a wildcard in the declared text, before any check that
    looks at the file system, so the refusal is the same wherever the links lead."""
    if _dot_dot_after_wildcard(declared):
        raise _dot_dot_refusal(declared)


def _confine_as_opened(written: str, roots: Tuple[str, ...], declared: str) -> None:
    """Refuse a path that leads out of every root when it is opened as written.

    A ``..`` after a symlink goes up from where the link leads, not from the link's name, so
    the normalised path can name another place than the one opened: both must be inside.
    ``realpath`` resolves as the file system opens. A ``..`` after a wildcard goes wherever
    each match leads, so it is refused from the declared text alone, before the file system is
    looked at.
    """
    _refuse_dot_dot_after_wildcard(declared)
    prefix, globbed = _local_glob_prefix(written)
    if globbed and ".." in Path(written[len(prefix) :]).parts:
        # A wildcard in the directory the declaration is made from, not in the declaration.
        raise _dot_dot_refusal(declared)
    _confine(prefix, roots, declared)
    _refuse_dot_dot_after_link(written, declared)


def _refuse_dot_dot_after_link(written: str, declared: str) -> None:
    """Raise when ``written`` goes up with ``..`` from a link.

    Read name by name, the way the text is written: a ``..`` that follows a name that is a
    link (or a junction) is refused, on every DuckDB version. The refusal names the path as
    declared.
    """
    here = ""
    for part in Path(written).parts:
        if part == "..":
            if os.path.islink(here) or _is_junction_path(here):
                raise _sandbox_error(
                    what=f"The contract declares {declared!r}, which goes up with '..' from a link",
                    why="A contract path may not go up from a link.",
                    fix="Declare the place the link leads to, without '..' after it.",
                )
            here = os.path.dirname(here)
        elif here == "":
            here = part
        else:
            here = os.path.join(here, part)


def _is_junction_path(path: str) -> bool:
    """Whether ``path`` is a Windows junction."""
    reads = getattr(os.path, "isjunction", None)
    if reads is not None:
        return bool(reads(path))
    if not _ON_WINDOWS:
        return False
    try:  # before Python 3.12: the reparse tag of the path itself
        return _reparse_tag_is_link(os.lstat(path).st_reparse_tag)  # type: ignore[attr-defined]
    except (OSError, AttributeError):
        return False


def _is_within(real: str, root: str) -> bool:
    return real == root or real.startswith(_with_sep(root))


def operator_allowed_dirs() -> Tuple[str, ...]:
    """The directories ``FLUID_DUCKDB_ALLOWED_DIRS`` adds, each ``realpath``-ed.

    Set by whoever runs the engine (``FLUID_DUCKDB_ALLOWED_DIRS=/shared/ref``),
    never by a contract. A relative entry, or one that resolves to the
    filesystem root, is refused rather than guessed at.
    """
    out: list = []
    for part in os.environ.get(OPERATOR_DIRS_ENV, "").split(os.pathsep):
        part = part.strip()
        if not part:
            continue
        expanded = os.path.expanduser(part)
        if not os.path.isabs(expanded):
            raise _sandbox_error(
                what=f"{OPERATOR_DIRS_ENV} entry {part!r} is not an absolute path",
                why="A relative entry would mean a different directory in every working directory.",
                fix=f"Set {OPERATOR_DIRS_ENV} to absolute directories, separated by {os.pathsep!r}.",
            )
        real = os.path.realpath(expanded)
        if real == os.path.realpath(os.sep):
            raise _sandbox_error(
                what=f"{OPERATOR_DIRS_ENV} entry {part!r} is the filesystem root",
                why="Allowing '/' lets a contract declare, and so read, every file.",
                fix="List the directories contracts may read and write, not '/'.",
            )
        if real not in out:
            out.append(real)
    return tuple(out)


def _confinement_roots(within: Iterable[Optional[PathLike]]) -> Tuple[str, ...]:
    roots: list = []
    for root in [*within, *operator_allowed_dirs()]:
        if root is None or str(root) == "":
            continue
        real = os.path.realpath(os.path.expanduser(os.fspath(root)))
        if real == os.path.realpath(os.sep):
            raise _sandbox_error(
                what="A declared-location root is the filesystem root",
                why="Confining declarations to '/' confines nothing.",
                fix="Confine declarations to the contract's directory and workspace.",
            )
        if real not in roots:
            roots.append(real)
    return tuple(roots)


def _confine(candidate: str, roots: Tuple[str, ...], declared: str) -> None:
    """Refuse ``candidate`` (from the declared ``declared``) beyond every root.

    The refusal names what the contract declares, never what it resolves to: the resolved
    path says where a symlink beyond the roots points, and whether one is there at all.
    """
    real = os.path.realpath(candidate)
    if any(_is_within(real, root) for root in roots):
        return
    where = ", ".join(roots) if roots else "none"
    raise _sandbox_error(
        what=(
            f"The contract declares {declared!r}, which resolves outside the directories it may "
            f"read and write ({where}). The operator can allow a directory with "
            f"{OPERATOR_DIRS_ENV}."
        ),
        why=(
            "A declared input, output or source is granted to the contract's SQL. "
            "Granted anywhere, a contract could read any file on this host (credentials, "
            "/proc, another tenant's data) just by declaring it."
        ),
        fix=(
            "Move the file under the contract's directory or its workspace, or, as the "
            f"operator, list its directory in {OPERATOR_DIRS_ENV} "
            f"(separated by {os.pathsep!r})."
        ),
    )


def declared_within(location: PathLike, *, within: Iterable[Optional[PathLike]]) -> bool:
    """Whether a declared local ``location`` resolves inside ``within`` or an operator directory.

    The question :func:`confine_declared` asks, answered rather than raised, for a caller that
    must not look at a path it may not read. False when it cannot be answered.
    """
    try:
        confine_declared(location, within=within)
    except (DuckDBSandboxError, OSError, ValueError):
        return False
    return True


def declared_output(location: str, *, within: Sequence[Any]) -> Tuple[Optional[str], Optional[str]]:
    """``(file, None)`` for a local output a contract declares, or ``(None, why)`` it is not read.

    ``file`` is the path :func:`confine_declared` checked, the one to open. ``why`` names
    ``location`` and says nothing about what is there: a file beyond the roots reads alike
    whether it exists or not. Ask before anything looks whether ``location`` is there.
    """
    try:
        return confine_declared(location, within=within), None
    except DuckDBSandboxError as refusal:
        if any(within) or operator_allowed_dirs() or _has_backslash(location):
            return None, spell(refusal.what)
        # A contract directly in $HOME or a temp directory is not a root, so no
        # directory is allowed for its outputs: say that, not a list of roots.
        return None, (
            f"The contract declares {location!r}, but its directory is not one an output "
            "may be read from (a home or temp directory itself). Move the contract into a "
            f"project folder, or set {OPERATOR_DIRS_ENV}."
        )
    except (OSError, ValueError, RuntimeError):
        return None, f"The contract declares {location!r}, which cannot be read as a path."


def declaration_roots(contract_dir: PathLike) -> list:
    """Where a contract in ``contract_dir`` may declare local files, for ``within=``.

    The folders ``with_declared`` confines a declaration to, bar the operator's
    ``FLUID_DUCKDB_ALLOWED_DIRS``, which it adds: the contract's own directory unless it
    is a broad one (``$HOME``, a temp directory), the FLUID workspace it sits in
    (:func:`workspace_grant`) and that workspace's upstream search roots.
    """
    from fluid_build.util.upstream_discovery import collect_search_roots

    directory = Path(contract_dir).resolve()
    granted = workspace_grant(directory).granted
    anchor = None if broad_root_reason(directory) else directory
    return [anchor, granted, *collect_search_roots(granted)]


def confine_declared(
    location: PathLike,
    *,
    within: Iterable[Optional[PathLike]],
    base: Optional[PathLike] = None,
) -> str:
    """The ``realpath`` of a declared local ``location``, refused outside ``within``.

    For a location the engine opens itself rather than grants to the SQL, such
    as a SQLite source it ``ATTACH``es before the lock: nothing bounds that open
    (and through DuckDB 1.5 the sqlite scanner's own client library is never
    bounded), so this check is the only one. Confined as
    :meth:`DuckDBAllowlist.with_declared` confines (``within`` plus
    ``FLUID_DUCKDB_ALLOWED_DIRS``); a relative ``location`` is resolved against
    ``base``, else the working directory. Open the returned path, the one that
    was checked: the ``realpath`` of the path as written, which is where the file system
    opens it.
    """
    raw = os.fspath(location)
    _refuse_declared_backslash(raw)
    with _readable_as_a_path(raw):
        _refuse_dot_dot_after_wildcard(raw)
        written = _as_written(raw, base)
    roots = _confinement_roots(within)
    with _readable_as_a_path(raw):
        _confine(os.path.normpath(written), roots, raw)
        _confine_as_opened(written, roots, raw)
        real = os.path.realpath(written)
        _look_at(real)
        refuse_backslash(real)
        return real


#: The longest string taken for a path (``PATH_MAX``); a longer one is text.
_SQL_LITERAL_MAX = 4096

#: One token of SQL that can hold a string: a comment (skipped), a quoted string, an
#: ``E'...'`` string, a ``$tag$...$tag$`` string or a quoted identifier. The groups are
#: unrolled (``[^']*(?:''[^']*)*``) so a string that never ends costs one pass, not a
#: backtrack per quote.
_SQL_TOKEN_RE = re.compile(
    r"""
      (?P<line>--[^\n]*)
    | (?P<block>/\*)
    | (?P<estr>(?<![A-Za-z0-9_$])[eE]'[^'\\]*(?:(?:\\.|'')[^'\\]*)*')
    | (?P<str>'[^']*(?:''[^']*)*')
    | (?P<dollar>(?<![A-Za-z0-9_$])\$(?:[A-Za-z_][A-Za-z0-9_]*)?\$)
    | (?P<ident>"[^"]*(?:""[^"]*)*")
    """,
    re.VERBOSE | re.DOTALL,
)

_GLOB_CHAR_RE = re.compile(r"[*?\[]")

#: After this many looks at names in one directory, it is listed once instead.
_SQL_LINK_LISTING_AFTER = 64

#: A single name with no directory, no wildcard and no ``~``: a file in the working directory.
_BARE_NAME_RE = re.compile(r"(?!\.\.?$)[^/\\*?\[~][^/\\*?\[]*\Z")

#: What can begin the whitespace between two strings that join (a space, a newline, a comment).
_SQL_JOIN_START = frozenset(" \t\r\n\f\v-")

#: Whitespace that holds a newline, then the quote that opens the next string. A ``--``
#: comment runs to the end of its line, and each part of the match starts with a character no
#: other part starts with, so a text matches in one way and one that does not match is read once.
_SQL_JOIN_RE = re.compile(r"[ \t\r\f\v]*(?:--[^\n]*)?\n(?:\s|--[^\n]*\n)*'")

#: The body of a string whose opening quote was just read, up to its closing quote.
_STRING_BODY_RE = re.compile(r"([^']*(?:''[^']*)*)'")
_ESTRING_BODY_RE = re.compile(r"([^'\\]*(?:(?:\\.|'')[^'\\]*)*)'", re.DOTALL)

_SQL_ESCAPES = {"b": "\b", "f": "\f", "n": "\n", "r": "\r", "t": "\t"}

#: A backslash escape of an ``E'...'`` string, or a doubled quote.
_ESTRING_ESCAPE_RE = re.compile(
    r"\\(?:([0-7]{1,3})|x([0-9A-Fa-f]{1,2})|u([0-9A-Fa-f]{4})|U([0-9A-Fa-f]{8})|(.))|''",
    re.DOTALL,
)


def _unescape_estring(body: str) -> str:
    """The text of an ``E'...'`` string body: ``\\b \\f \\n \\r \\t``, octal and hex bytes,
    ``\\uXXXX`` and ``\\UXXXXXXXX``, any other ``\\c`` as ``c``, and ``''`` as ``'``.
    """
    if "\\" not in body and "''" not in body:
        return body
    out = bytearray()
    pos = 0
    for match in _ESTRING_ESCAPE_RE.finditer(body):
        out += body[pos : match.start()].encode("utf-8", "replace")
        pos = match.end()
        octal, hexa, short, long_, other = match.groups()
        if octal is not None:
            out.append(int(octal, 8) & 0xFF)
        elif hexa is not None:
            out.append(int(hexa, 16))
        elif short is not None or long_ is not None:
            try:
                out += chr(int(short or long_, 16)).encode("utf-8", "replace")
            except (ValueError, OverflowError):
                out += match.group().encode("utf-8")
        elif other is not None:
            out += _SQL_ESCAPES.get(other, other).encode("utf-8", "replace")
        else:
            out += b"'"
    out += body[pos:].encode("utf-8", "replace")
    return out.decode("utf-8", "surrogateescape")


def _sql_literals(sql: str) -> Iterator[str]:
    """Each string (and quoted identifier) in ``sql``, unquoted; comments are skipped.

    A scanner for the quoting forms DuckDB reads, not a parser: ``'...'`` with ``''`` for a
    quote, ``E'...'`` with backslash escapes, ``$$...$$`` and ``$tag$...$tag$``, ``"..."``,
    ``-- line`` and nested ``/* block */`` comments. A string that is never closed ends the
    scan: the statement does not parse either.
    """
    pos = 0
    search = _SQL_TOKEN_RE.search
    while True:
        match = search(sql, pos)
        if match is None:
            return
        kind = match.lastgroup
        pos = match.end()
        if kind == "str" or kind == "estr":
            escaped = kind == "estr"
            text = match.group()
            parts = [_unescape_estring(text[2:-1]) if escaped else text[1:-1].replace("''", "'")]
            # Strings separated only by whitespace that holds a newline are one string.
            while pos < len(sql) and sql[pos] in _SQL_JOIN_START:
                joined = _SQL_JOIN_RE.match(sql, pos)
                if joined is None:
                    break
                body = (_ESTRING_BODY_RE if escaped else _STRING_BODY_RE).match(sql, joined.end())
                if body is None:
                    break
                pos = body.end()
                chunk = body.group(1)
                parts.append(_unescape_estring(chunk) if escaped else chunk.replace("''", "'"))
            yield "".join(parts)
        elif kind == "ident":
            yield match.group()[1:-1].replace('""', '"')
        elif kind == "dollar":
            tag = match.group()
            close = sql.find(tag, pos)
            if close < 0:
                return
            yield sql[pos:close]
            pos = close + len(tag)
        elif kind == "block":
            depth = 1
            while depth:
                opened, closed = sql.find("/*", pos), sql.find("*/", pos)
                if closed < 0:
                    return
                if 0 <= opened < closed:
                    depth, pos = depth + 1, opened + 2
                else:
                    depth, pos = depth - 1, closed + 2


def _home_expanded(path: str) -> str:
    """``path`` with a leading ``~`` read as ``$HOME``, as DuckDB reads it (and only so)."""
    if path == "~" or path.startswith("~/"):
        home = os.environ.get("HOME")
        if home:
            return home + path[1:]
    return path


def _file_uri_path(literal: str) -> str:
    """The local path of a ``file:`` URI, else ``literal`` as it is.

    ``file:///x``, ``file://localhost/x`` and ``file://LOCALHOST/x`` are ``/x``, and ``file:/x``
    is ``/x``. A ``file://`` URI on any other host is not a local path: ``""``.
    """
    if literal[:5].lower() == "file:":
        rest = literal[5:]
        if rest.startswith("//"):
            host, slash, tail = rest[2:].partition("/")
            if host.lower() in ("", "localhost"):
                return "/" + tail if slash else ""
            return ""
        return rest
    return literal


def _sql_path_candidate(literal: str) -> str:
    """The local path ``literal`` may name, or ``""`` when it cannot be one.

    Skipped: empty, over :data:`_SQL_LITERAL_MAX`, with a NUL, and a URL
    (``s3://``, ``https://``).
    """
    if not literal or len(literal) > _SQL_LITERAL_MAX or "\0" in literal:
        return ""
    path = _file_uri_path(literal)
    if is_remote_location(path):
        return ""
    return path


def _refuse_object_store_url_parameters(sql: str, *, globs: bool = True) -> None:
    """Refuse an object-store URL in ``sql`` that carries a query string or a fragment.

    DuckDB reads ``?s3_endpoint=...`` on such a URL as a setting of that one request, so the
    endpoint, the region and the addressing style belong in the binding or in the secret, never
    in a URL the SQL spells. Applies whether or not an operator allow list is set.
    """
    if not sql:
        return
    from ._object_store_policy import (
        ObjectStoreNotAllowedError,
        is_object_store_url,
        refuse_s3_glob,
        shown_location,
    )

    for literal in _sql_literals(sql):
        if globs:
            refuse_s3_glob(literal)
        if ("?" in literal or "#" in literal) and is_object_store_url(literal):
            raise ObjectStoreNotAllowedError(
                what=f"the SQL names the object-store URL {shown_location(literal)!r} with a query",
                why="A ? or # on an object-store URL is refused in SQL.",
                fix=(
                    "Name the object as scheme://bucket/key. Put the endpoint, region or "
                    "addressing style in the binding, in the credential secret or in "
                    "AWS_ENDPOINT_URL[_S3] and AWS_REGION, not in the URL."
                ),
                doc=doc_url(),
            )


def confine_sql_paths(
    sql: str, allow: "DuckDBAllowlist", *, base: Optional[PathLike] = None
) -> None:
    """Refuse ``sql`` that names a local path leading beyond what ``allow`` grants whole.

    A path named in SQL is confined as the file system resolves it: every link followed,
    whether or not the file is there yet, as a declared path is (:func:`confine_declared`).
    Every string in ``sql`` that names a path lying lexically inside a directory ``allow``
    grants whole (a relative path is taken from ``base``, else the working directory, where
    DuckDB opens it) must resolve inside those directories or a path granted singly. A string
    that is not inside a granted directory, and a URL, raises nothing here.

    Raises :class:`DuckDBSandboxError`, naming the string and the directories, the same
    whether or not the link's target exists. The strings read are the single-quoted
    (``E'...'`` included), dollar-quoted and double-quoted literals of ``sql``.
    """
    # A glob in an S3 URL is only a problem when the SQL may read a remote prefix: with none
    # granted, DuckDB refuses any object-store read, and a pattern in a string stays text.
    _refuse_object_store_url_parameters(sql, globs=bool(allow.remote_prefixes))
    if not allow.dirs or not sql:
        return
    cwd = os.fspath(base) if base is not None else os.getcwd()
    fold = _fold if _CASE_INSENSITIVE_FS else str
    granted = tuple(
        dict.fromkeys(fold(d) for d in (*allow.dirs, *map(os.path.realpath, allow.dirs)))
    )
    granted_inside = tuple(_with_sep(d) for d in granted)
    roots = tuple(dict.fromkeys(os.path.realpath(p) for p in (*allow.dirs, *allow.paths)))
    roots_folded = tuple(fold(r) for r in roots)
    roots_inside = tuple(_with_sep(r) for r in roots_folded)
    heads: Dict[str, str] = {}
    cwd_real = os.path.realpath(cwd)
    cwd_leaf_dir = (
        _with_sep(cwd_real)
        if fold(cwd_real) in granted or fold(cwd_real).startswith(granted_inside)
        else None
    )

    def inside_roots(path: str) -> bool:
        folded = fold(path)
        return folded in roots_folded or folded.startswith(roots_inside)

    looked: Dict[str, int] = {}
    link_free: Set[str] = set()

    def is_link(directory: str, leaf: str) -> bool:
        """Whether ``leaf``, in the resolved ``directory``, is a symbolic link.

        One look per name; but once a directory has been asked about often, it is listed
        once, and when it holds no link at all no name in it is looked at again.
        """
        if directory in link_free:
            return False
        count = looked[directory] = looked.get(directory, 0) + 1
        if count == _SQL_LINK_LISTING_AFTER:
            # A folder that cannot be listed is looked at name by name.
            with contextlib.suppress(OSError), os.scandir(directory) as entries:
                if not any(entry.is_symlink() for entry in entries):
                    link_free.add(directory)
                    return False
        return os.path.islink(leaf)

    def real(path: str) -> str:
        """``os.path.realpath(path)``, with each directory's links followed once."""
        head, tail = os.path.split(path)
        if not tail:
            return os.path.realpath(path)
        resolved = heads.get(head)
        if resolved is None:
            resolved = heads[head] = os.path.realpath(head)
        leaf = os.path.join(resolved, tail)
        return os.path.realpath(leaf) if is_link(resolved, leaf) else leaf

    seen: Set[str] = set()
    for literal in _sql_literals(sql):
        if literal in seen:
            continue
        seen.add(literal)
        candidate = _sql_path_candidate(literal)
        if not candidate:
            continue
        if cwd_leaf_dir is not None and _BARE_NAME_RE.match(candidate):
            # A name in the working directory, which this grants whole: one look at the
            # name itself, no normalising and no directory to look up.
            leaf = cwd_leaf_dir + candidate
            if inside_roots(os.path.realpath(leaf) if is_link(cwd_real, leaf) else leaf):
                continue
        written = _home_expanded(candidate)
        if written.startswith("//"):
            # ``normpath`` keeps exactly two leading slashes; DuckDB opens the path as ``/``.
            written = "/" + written.lstrip("/")
        if not os.path.isabs(written):
            written = os.path.join(cwd, written)
        normal = os.path.normpath(written)
        folded = fold(normal)
        if folded not in granted and not folded.startswith(granted_inside):
            continue
        globbed = _GLOB_CHAR_RE.search(normal) is not None
        prefix = _local_glob_prefix(normal)[0] if globbed else normal
        found = real(prefix)
        if inside_roots(found) and (
            globbed
            or ".." not in written.replace("\\", "/").split("/")
            or inside_roots(os.path.realpath(written))
        ):
            continue
        raise _sandbox_error(
            what=(
                f"The SQL names the path {literal!r}, which resolves outside the directories it "
                f"may read and write ({', '.join(roots)}). The operator can allow a directory "
                f"with {OPERATOR_DIRS_ENV}."
            ),
            why=(
                "A path named in SQL is confined as the file system resolves it, every link "
                "followed, whether or not the file is there yet."
            ),
            fix=(
                "Name a file under the contract's directory or its workspace whose links lead "
                f"inside them, or, as the operator, list its directory in {OPERATOR_DIRS_ENV} "
                f"(separated by {os.pathsep!r})."
            ),
        )


#: The allowlist each connection :func:`secure_duckdb_connect` opened was confined to, for
#: :func:`confine_connection_sql`. Weak: it does not keep a connection open.
_CONNECTION_ALLOWLISTS: "weakref.WeakKeyDictionary[Any, DuckDBAllowlist]" = (
    weakref.WeakKeyDictionary()
)

#: The database scanners DuckDB has loaded, by the names ``duckdb_extensions()`` gives them. One
#: stays loaded after the lock and reaches beyond it through DuckDB 1.5 (the module docstring).
_DATABASE_SCANNERS = ("mysql_scanner", "postgres_scanner", "sqlite_scanner")

#: A function each scanner puts in the catalog, on DuckDB 1.5 and 2.0 alike: a catalog that holds
#: one has the scanner loaded, whichever connection or cursor of the instance asks.
_SCANNER_FUNCTIONS = {
    "mysql_query": "mysql_scanner",
    "postgres_query": "postgres_scanner",
    "sqlite_scan": "sqlite_scanner",
}

#: The scanners each connection from :func:`secure_duckdb_connect` had loaded when it locked, for a
#: connection that has one: :func:`confine_connection_sql` refuses any SQL on it.
_CONNECTION_SCANNERS: "weakref.WeakKeyDictionary[Any, FrozenSet[str]]" = weakref.WeakKeyDictionary()


#: The kinds of statement a build's SQL may hold, as the connection's own parser names them
#: (``StatementType``): queries and the statements that change tables in memory. Read from the
#: SQL shipped with forge (templates, examples, fixtures, test contracts). Everything else is
#: refused, so a kind added to DuckDB later is refused until it is listed here: ``COPY`` (both
#: directions), ``EXPORT``, ``ATTACH``, ``PRAGMA``, ``SET``, ``CALL``, ``LOAD``, ``PREPARE``,
#: ``EXECUTE``, ``EXPLAIN`` (``EXPLAIN ANALYZE`` runs its statement) and the rest. ``MULTI`` is
#: how a ``PIVOT`` without an ``IN`` list reads on DuckDB 2.
_ALLOWED_STATEMENT_KINDS = frozenset(
    {"SELECT", "CREATE", "INSERT", "UPDATE", "DELETE", "DROP", "MULTI"}
)

#: What the refusal says about a kind that writes a file or database of its own.
_FILE_WRITING_KINDS = {
    "COPY": "a COPY statement",
    "EXPORT": "an EXPORT DATABASE statement",
    "COPY_DATABASE": "a COPY FROM DATABASE statement",
    "ATTACH": "an ATTACH statement",
}


def _statement_refusal(kind: str) -> DuckDBSandboxError:
    writes = _FILE_WRITING_KINDS.get(kind)
    what = (
        f"The SQL holds {writes}, which writes a file or database of its own"
        if writes
        else f"The SQL holds a statement of kind {kind}, which a build's SQL may not hold"
    )
    return _sandbox_error(
        what=what,
        why="A build writes only the files the provider writes and checks.",
        fix=(
            "Keep to SELECT, CREATE, INSERT, UPDATE, DELETE and DROP. Read files with "
            "read_csv or read_parquet in a SELECT, or INSERT INTO t SELECT * FROM "
            "read_csv(...), and declare an extra output as another expose."
        ),
    )


#: The words a statement of kind ``MULTI`` (DuckDB 2: a ``PIVOT`` without an ``IN`` list, in
#: any statement) may begin with. ``COPY (... PIVOT ...) TO`` and ``EXPLAIN ANALYZE ...`` are
#: ``MULTI`` too, so the kind alone does not say what it does.
_MULTI_FIRST_WORDS = frozenset(
    {"SELECT", "WITH", "FROM", "VALUES", "PIVOT", "UNPIVOT", "CREATE", "INSERT", "UPDATE"}
    | {"DELETE", "DROP", "("}
)


def _raw_tokens(sql: str) -> List[Tuple[str, str]]:
    """``(kind, text)`` for each token of ``sql``, comments left out, as DuckDB's own tokenizer
    reads it (``kind``: identifier, keyword, string_const, numeric_const, operator).

    The tokenizer reports UTF-8 byte offsets, so the text is cut from the encoded bytes: a
    character outside ASCII before a token (in a comment, a string, an alias) does not move it.
    Raises ``duckdb.Error`` when the text cannot be tokenized.
    """
    import duckdb

    found = duckdb.tokenize(sql)
    data = sql.encode("utf-8")
    out: List[Tuple[str, str]] = []
    for index, (offset, kind) in enumerate(found):
        name = getattr(kind, "name", str(kind))
        if name == "comment":
            continue
        end = found[index + 1][0] if index + 1 < len(found) else len(data)
        text = data[offset:end].decode("utf-8", errors="replace").strip()
        out.append((name, text))
    return out


def _words(sql: str) -> List[Tuple[str, str]]:
    """``(kind, text)`` for each token of ``sql``, comments left out, as DuckDB's own
    tokenizer reads it (``kind``: identifier, keyword, string, number, operator).

    Raises ``duckdb.Error`` when the text cannot be tokenized.
    """
    return [_word(name, text) for name, text in _raw_tokens(sql)]


def _word(kind: str, text: str) -> Tuple[str, str]:
    """One token as ``(kind, text)``: a name without its quotes, an operator by its first
    character."""
    if kind in ("identifier", "keyword"):
        quoted = re.match(r'"((?:[^"]|"")*)"', text) or re.match(r"`((?:[^`]|``)*)`", text)
        if quoted:
            return "identifier", quoted.group(1).replace('""', '"').replace("``", "`")
        word = re.match(r"[\w$]*", text)
        return kind, word.group(0) if word else ""
    return ("operator", text[:1]) if kind == "operator" else (kind, text)


#: A word after which a name is the name of something being made or filled, not a call:
#: ``CREATE TABLE query (id INT)``, ``INSERT INTO query (id) ...``, ``WITH query (a) AS ...``.
_NAMES_A_THING = frozenset({"table", "into", "view", "macro", "with", "exists", "recursive"})


def _calls_a_refused_function(sql: str) -> bool:
    """Whether ``sql`` names one of the refused functions (called) or log relations.

    Read from DuckDB's own tokens, so a comment between the name and ``(`` hides nothing, and a
    name inside a string or a comment is not a call. Falls back to the text pattern of
    :func:`names_refused_duckdb_function` when the text cannot be tokenized.
    """
    try:
        raw = _raw_tokens(sql)
        words = [_word(name, text) for name, text in raw]
        shows = _names_show(raw)
    except Exception:  # noqa: BLE001 - the run raises DuckDB's own error for text it cannot read
        return names_refused_duckdb_function(sql) or names_duckdb_setting_reader(sql)
    if shows:
        return True
    for index, (kind, text) in enumerate(words):
        if kind not in ("identifier", "keyword"):
            continue
        name = text.lower()
        if name in DUCKDB_LOG_RELATIONS or name in DUCKDB_SETTING_RELATIONS:
            return True
        if (name in DUCKDB_REFUSED_FUNCTIONS or name in DUCKDB_SETTING_READERS) and _is_called(
            words, index
        ):
            return True
    return False


def _names_show(raw: List[Tuple[str, str]]) -> bool:
    """Whether the tokens ``raw`` of a statement hold a ``SHOW`` query, read from DuckDB's own tokens
    (:func:`~fluid_build.providers._sql_safety.show_opens_a_query` holds the rule). A string and a
    quoted name are left as a mark (:data:`INERT_MARK`), a comment is not a token, and an operator
    is read by its first character, as DuckDB 1.5 puts a comment after it in its token."""
    tokens: List[Tuple[bool, str]] = []
    for kind, text in raw:
        if kind == "operator":
            tokens.append((False, text[:1]))
        elif kind == "string_const" or text[:1] in ('"', "`"):
            tokens.append((False, INERT_MARK))
        else:
            tokens.append((kind in ("keyword", "identifier"), text))
    return show_opens_a_query(tokens)


def _is_called(words: List[Tuple[str, str]], index: int) -> bool:
    """Whether the name at ``index`` is followed by ``(`` and is not the name of a thing being
    made or filled (:data:`_NAMES_A_THING`)."""
    following = words[index + 1] if index + 1 < len(words) else ("", "")
    before = words[index - 1][1].lower() if index else ""
    return following == ("operator", "(") and before not in _NAMES_A_THING


def _multi_may_run(query: str) -> bool:
    """Whether a statement of kind ``MULTI`` begins with a word a build's SQL may begin with."""
    try:
        words = _words(query)
    except Exception:  # noqa: BLE001
        return False
    return bool(words) and words[0][1].upper() in _MULTI_FIRST_WORDS


def _names_a_secret(query: str, *, anywhere: bool = False) -> bool:
    """Whether the statement ``query`` is ``CREATE [OR REPLACE] [TEMP[ORARY]|PERSISTENT] SECRET``
    or ``DROP [TEMP[ORARY]|PERSISTENT] SECRET``, read from DuckDB's own tokens (so case and
    comments do not matter, and ``CREATE TABLE secret`` is not one).

    With ``anywhere`` the text may hold several statements, and any one of them counts.
    """
    try:
        words = [text.lower() for kind, text in _words(query) if kind in ("identifier", "keyword")]
    except Exception:  # noqa: BLE001 - text that cannot be tokenized is refused by the caller
        return True
    starts = [i for i, word in enumerate(words) if word in ("create", "drop")] if anywhere else [0]
    for start in starts:
        if start >= len(words) or words[start] not in ("create", "drop"):
            continue
        for word in words[start + 1 :]:
            if word in ("or", "replace", "temp", "temporary", "persistent"):
                continue
            if word == "secret":
                return True
            break
    return False


def _statement_text(statement: Any) -> Optional[str]:
    """The text of ``statement``, or ``None`` when this DuckDB cannot give it.

    DuckDB 1.5.0 raises for the statements a ``PIVOT`` is rewritten into, where 1.5.6 and 2.x
    return the text (or an empty one).
    """
    try:
        return statement.query
    except (IndexError, ValueError, RuntimeError):
        return None


def _refuse_file_writing_statements(con: Any, sql: str) -> None:
    """Raise for ``sql`` that holds a statement kind a build's SQL may not hold.

    Every statement is read before any runs, by the connection's own parser, and its kind
    must be one of :data:`_ALLOWED_STATEMENT_KINDS`: ``COPY`` is refused in both directions,
    ``ATTACH`` outright, so no file is written or opened by a statement of its own. A call to a
    function that runs text as SQL, switches on logging or lists the connection's secrets is
    refused too (the names of
    :data:`fluid_build.providers._sql_safety.DUCKDB_REFUSED_FUNCTIONS`). SQL that does not
    parse is left to the run, which refuses it before any statement runs.
    """
    try:
        statements = con.extract_statements(sql)
    except Exception:  # noqa: BLE001 - the run raises DuckDB's own parser error for it
        return
    texts: List[str] = []
    unread = False
    # The part of the parser that is idle without such a character reads every text as it is.
    space_like = any(_is_space_like(ch) for ch in sql)
    for statement in statements:
        try:
            kind = statement.type.name
        except ValueError:  # a kind this DuckDB has that its Python enum lacks
            kind = "UNKNOWN"
        text = _statement_text(statement)
        if kind == "TRANSACTION" and not (text or "").strip():
            continue  # DuckDB 1.5 brackets what a PIVOT is rewritten to; the text has none
        if kind not in _ALLOWED_STATEMENT_KINDS:
            raise _statement_refusal(kind)
        readable = text is not None and bool(text.strip())
        if readable:
            texts.append(text or "")
        else:
            unread = True
        if kind in ("CREATE", "DROP", "MULTI") and (
            _names_a_secret(text or "")
            if readable
            else _names_a_secret(sql, anywhere=True)  # no text to read: look at all of the input
        ):
            raise _sandbox_error(
                what="The SQL creates or drops a secret",
                why="The engine sets up the credentials a run needs; a build's SQL does not.",
                fix=(
                    "Remove the CREATE SECRET or DROP SECRET statement. The credentials and "
                    "the endpoint of an object store come from the environment's AWS "
                    "settings (the credential chain and AWS_ENDPOINT_URL_S3), set by the "
                    "operator."
                ),
            )
        if kind == "MULTI" and not _multi_may_run(text or ""):
            raise _statement_refusal("MULTI")
    if unread:
        # A statement this DuckDB gives no text for (what a PIVOT without an IN list is rewritten
        # to, on 1.5.x): the raw input is all there is to read, and a white-space-like character
        # outside a string, a quoted name and a comment would join a word to the name after it.
        # One inside them changes no token, so the raw read stays sound.
        if _space_like_outside_inert_text(sql):
            raise _sandbox_error(
                what="The SQL holds a Unicode space or format character outside a string",
                why=(
                    "DuckDB reads it as white space but keeps it in the next token, and the text "
                    "of this statement is not available to read by."
                ),
                fix=(
                    "Replace the character with an ordinary space, or remove it; inside a "
                    "string, a quoted name or a comment it is fine."
                ),
            )
        texts.append(sql)
    elif space_like:
        # Every statement has its text: each must read back as itself. (When one has none, the
        # texts of the others are SQL that DuckDB generated for a rewrite on 1.5.x, not the
        # input, and not a fixed point; the engine parses the whole input once there, and the
        # raw input is read.)
        for text in texts:
            _refuse_unstable_text(con, text)
    # What the parser read of each statement: a Unicode space or an invisible format character
    # outside a string or a quoted name is already a plain space there, so a name it joined to
    # the word before reads as the name it is.
    if any(_calls_a_refused_function(text) for text in texts):
        raise _sandbox_error(
            what=(
                "The SQL calls a function that runs text as SQL, changes logging, lists secrets "
                "or reads settings"
            ),
            why="A build's SQL runs as it is written: no statement is put together at run time.",
            fix=(
                "Write the query out as a SELECT, without query(), enable_logging(), "
                "duckdb_secrets(), current_setting() and the like."
            ),
        )


def _refuse_unstable_text(con: Any, text: str) -> None:
    """Refuse a statement whose text the parser reads differently the second time.

    DuckDB 2.x runs a statement by parsing its text again, and a relation reads it again later;
    the part of the parser that turns a Unicode space or a format character into a plain space
    starts fresh each time, with its own idea of where a string or a comment ends. A text that
    reads back as itself reads back as itself every time, so what the checks read is what runs. A
    text that does not (a quote inside a block comment, an E string with an escaped quote, then
    an invisible character in the next statement) could run as a different statement from the
    one that was checked.
    """
    try:
        again = con.extract_statements(text)
    except Exception:  # noqa: BLE001 - a text DuckDB cannot read again is not one to trust
        again = []
    back = _statement_text(again[0]) if len(again) == 1 else None
    if back is None or back.strip() != text.strip():
        raise _sandbox_error(
            what=(
                "The SQL holds a Unicode space or format character that DuckDB reads "
                "differently the second time"
            ),
            why=(
                "The text of a statement changes when DuckDB reads it again, so the names it "
                "calls cannot be checked."
            ),
            fix="Remove the character, or write it inside a quoted string.",
        )


def _space_like_outside_inert_text(sql: str) -> bool:
    """Whether ``sql`` holds a character of :func:`_is_space_like` outside every string constant,
    quoted name and comment, as DuckDB's own tokens say (a token's text runs from its offset to
    the next token's). Text that does not tokenize counts as holding one if it holds any."""
    import duckdb

    if not any(_is_space_like(ch) for ch in sql):
        return False
    try:
        found = duckdb.tokenize(sql)
    except Exception:  # noqa: BLE001 - text that cannot be read is judged as a whole
        return True
    data = sql.encode("utf-8")
    for index, (offset, kind) in enumerate(found):
        name = getattr(kind, "name", str(kind))
        end = found[index + 1][0] if index + 1 < len(found) else len(data)
        text = data[offset:end].decode("utf-8", errors="replace")
        if name in ("comment", "string_const") or text.lstrip()[:1] in ('"', "`"):
            continue
        # DuckDB 1.5 has no comment tokens: a comment is part of the span of the token before it.
        # No operator or word contains a comment mark (the tokenizer ends it there), so what
        # follows the first one in a span is comment text and white space.
        cut = re.search(r"--|/\*", text)
        if cut:
            text = text[: cut.start()]
        if any(_is_space_like(ch) for ch in text):
            return True
    return False


def _is_space_like(ch: str) -> bool:
    """A non-ASCII character that may be read as white space by DuckDB's tokenizer or that is
    invisible: a Unicode space separator, or a format character (zero-width space, word joiner,
    byte order mark and the other invisible ones). A superset of what DuckDB strips, so the
    refusals that use it fail closed."""
    return ord(ch) >= 128 and unicodedata.category(ch) in ("Zs", "Cf")


def _scanners_in_catalog(con: Any) -> FrozenSet[str]:
    """The database scanners loaded in the database ``con`` reads, from its catalog.

    The catalog is the database's, so a cursor sees what its connection loaded; it is readable
    after the lock, where ``duckdb_extensions()`` is not. An object that is no DuckDB connection (a
    test double) has none. A failure to read the catalog is raised as it is.
    """
    try:
        import duckdb
    except ImportError:  # pragma: no cover - nothing to ask without duckdb
        return frozenset()
    if not isinstance(con, duckdb.DuckDBPyConnection):
        return frozenset()
    names = ", ".join(quote_ansi_string_literal(name) for name in sorted(_SCANNER_FUNCTIONS))
    with con.cursor() as cursor:
        rows = cursor.execute(
            f"SELECT DISTINCT function_name FROM duckdb_functions() WHERE function_name IN ({names})"
        ).fetchall()
    return frozenset(_SCANNER_FUNCTIONS[str(row[0])] for row in rows)


def confine_connection_sql(con: Any, sql: str) -> None:
    """:func:`confine_sql_paths`, the check of the folders for links and the check of the
    statements, for ``sql`` about to run on ``con``, a connection from here.

    The one call every place that runs contract SQL makes first. On a connection that has a
    database scanner loaded, any SQL is refused, on every DuckDB version: through DuckDB 1.5 the
    scanner reaches files and hosts the allowlist does not grant, so only the engine's own queries
    run there, directly. A connection from here carries a record of its scanners. Any other
    object, such as a cursor from ``con.cursor()`` (which shares its connection's database, scanner
    and all) or a connection this module did not open, is asked its database's catalog instead.
    Such an object has no allowlist to check against, so SQL on it is otherwise let through.
    """
    try:
        allow = _CONNECTION_ALLOWLISTS.get(con)
        scanners = _CONNECTION_SCANNERS.get(con)
    except TypeError:
        allow = scanners = None
    if allow is None and scanners is None:
        scanners = _scanners_in_catalog(con)
    if scanners:
        raise _sandbox_error(
            what="SQL was about to run on a connection that reads a source database",
            why=(
                "A database scanner is loaded on this connection, and through DuckDB 1.5 it "
                "reaches files and hosts the allowlist does not grant: sqlite_scan and ATTACH ... "
                "(TYPE sqlite) open any SQLite file the process can read, and postgres_scan "
                "connects to any host. So only the engine's own queries run on such a "
                f"connection, on every DuckDB version. Loaded here: {', '.join(sorted(scanners))}."
            ),
            fix=(
                "This is a fault in fluid, not in the contract: report it with the command "
                "that was run. The SQL does not run until it is fixed."
            ),
        )
    if allow is not None:
        # The directory of a single granted file is looked at now, not when the connection
        # opened: only the contract's SQL names paths of its own.
        _refuse_backslash_names(allow)
        _refuse_outward_links(allow, files=True)
        confine_sql_paths(sql, allow)
        _refuse_file_writing_statements(con, sql)


def copy_tmp_path(path: PathLike) -> str:
    """The file DuckDB's ``COPY ... TO path`` writes first when ``path`` exists.

    ``tmp_<name>`` in the same directory, renamed over ``path`` once written
    (``plan_copy_to_file.cpp``, DuckDB 1.5). DuckDB does this for a local file
    that exists; never for a URL, ``PARTITION_BY`` or ``PER_THREAD_OUTPUT``.
    """
    head, name = os.path.split(os.fspath(path))
    return os.path.join(head, "tmp_" + name)


#: The longest file name the usual file systems hold, in bytes (POSIX ``NAME_MAX``).
_NAME_MAX = 255


def copy_tmp_paths(path: PathLike) -> Tuple[str, ...]:
    """What to grant beside an output ``path`` for its rewrite: :func:`copy_tmp_path`, or nothing.

    Nothing for a URL or an existing directory, which DuckDB writes in place (a
    directory output that is itself a granted root would put one outside every
    root), nor for a ``tmp_`` name longer than ``NAME_MAX``, which DuckDB could
    not create either and which a grant's own checks cannot ``stat``.
    """
    raw = os.fspath(path)
    if is_remote_location(raw) or os.path.isdir(os.path.expanduser(raw)):
        return ()
    sibling = copy_tmp_path(raw)
    if len(os.fsencode(os.path.basename(sibling))) > _NAME_MAX:
        return ()
    return (sibling,)


def unaliased_dir(path: PathLike, *, within: Iterable[Optional[PathLike]] = ()) -> Optional[str]:
    """``path`` as an absolute directory to grant, or ``None`` if it is an alias.

    For a directory the engine grants by convention, not because the contract
    declared it: the local provider's ``./runtime``. It is resolved in the
    working directory, which is usually the contract's own, so the contract's
    repository can ship ``runtime`` as a symlink (``runtime -> ../../..``) and,
    because DuckDB realpaths allowlist entries, have ``$HOME`` granted. Returned
    only when its realpath is where its name says it is (the realpath of its
    parent, joined with its name) or inside one of ``within``; otherwise
    ``None``, and the caller grants nothing for it.
    """
    lexical = os.path.normpath(os.path.abspath(os.fspath(path)))
    real = os.path.realpath(lexical)
    parent, name = os.path.split(lexical)
    if real == os.path.join(os.path.realpath(parent), name):
        return lexical
    for root in within:
        if root is None or str(root) == "":
            continue
        real_root = os.path.realpath(os.path.expanduser(os.fspath(root)))
        if real_root != os.path.realpath(os.sep) and _is_within(real, real_root):
            return lexical
    return None


#: The default file systems on macOS (APFS, HFS+) and Windows (NTFS) ignore
#: case, so ``/Users/Me`` names ``/users/me`` there; elsewhere it does not.
_CASE_INSENSITIVE_FS = sys.platform == "darwin" or sys.platform.startswith("win")

#: Where every user's scratch files live. ``/private/...`` is what macOS
#: resolves ``/tmp`` and ``/var`` to; ``/private/var/folders`` holds each
#: user's ``$TMPDIR``. :func:`tempfile.gettempdir` adds this process's own.
#: These paths are only compared against, to refuse granting them; nothing is
#: ever created or written under them, so bandit's B108 does not apply.
_SYSTEM_TEMP_DIRS = (
    "/tmp",  # nosec B108
    "/var/tmp",  # nosec B108
    "/private/tmp",
    "/private/var/tmp",
    "/private/var/folders",
    # Linux shared memory: world-writable, like /tmp.
    "/dev/shm",  # nosec B108
    "/run/shm",
)

#: Where accounts' home directories live (Linux, macOS, Fedora Atomic). One of
#: them, or the directory itself, holds other users' files, whoever runs fluid
#: (``root`` has ``HOME=/root``, so ``/home/alice`` is not "your" home).
_HOMES_PARENTS = ("/home", "/Users", "/var/home")

#: The system temp directories that issue each user a nested ``$TMPDIR``
#: (macOS: ``/private/var/folders/<a>/<b>/T``). A directory between one of
#: these and :func:`tempfile.gettempdir` is that user's scratch space too.
_PER_USER_TEMP_PARENTS = ("/private/var/folders",)

#: :func:`broad_root_reason` codes, as a reader would say them.
BROAD_ROOT_REASONS = {
    "filesystem_root": "the filesystem root",
    "home": "your home directory",
    "home_ancestor": "a directory that holds your home directory",
    "temp_root": "a system temp directory, or a directory that holds one",
    "user_home": "an account's home directory, or the directory that holds them",
    # A workspace_grant code, not a broad_root_reason one.
    "outside_repository": "above the version-control repository the contract is in",
}

#: What marks a directory as the root of a version-control checkout. ``.git``
#: is a file in a worktree or a submodule, so either kind counts.
_VCS_MARKERS = (".git", ".hg")


def _fold(real: str) -> str:
    return real.casefold() if _CASE_INSENSITIVE_FS else real


def _home_dirs() -> Tuple[str, ...]:
    """``$HOME`` (as DuckDB's ``~`` reads it) and the account's own home, ``realpath``-ed."""
    homes = [os.path.expanduser("~")]
    try:
        import pwd

        homes.append(pwd.getpwuid(os.getuid()).pw_dir)
    except (ImportError, KeyError, OSError):  # Windows, or a uid with no entry
        pass
    return tuple({os.path.realpath(h) for h in homes if h and os.path.isabs(h)})


def broad_root_reason(path: PathLike) -> Optional[str]:
    """Why granting the directory ``path`` whole would grant the host, else ``None``.

    ``"filesystem_root"``; ``"home"`` for ``$HOME`` and ``"home_ancestor"``
    for a directory that holds it (``/Users``, ``/home``); ``"temp_root"``
    for a system temp directory (``/tmp``, ``/var/tmp``, ``$TMPDIR``, macOS's
    ``/private/var/folders``, ``/dev/shm``) or a directory that holds one;
    ``"user_home"`` for another account's home (``/home/alice`` when root
    runs fluid) or the directory that holds them (``_HOMES_PARENTS``). Every other
    directory, a project below ``$HOME`` or ``/tmp`` included, is ``None``.
    ``$TMPDIR`` counts as held only when the system issued it (below
    ``_PER_USER_TEMP_PARENTS``): one pointed into a project
    (``TMPDIR=~/src/lab/.tmp``) is refused itself, but leaves its project a
    project. Compared after ``realpath`` (DuckDB resolves symlinks in its
    allowlist the same way), and without case where the file system ignores it.
    """
    real = os.path.realpath(os.path.expanduser(os.fspath(path)))
    if os.path.dirname(real) == real:  # '/', or a Windows drive or share root
        return "filesystem_root"
    folded = _fold(real)
    own_temp = _fold(os.path.realpath(tempfile.gettempdir()))
    system_temps = [_fold(os.path.realpath(t)) for t in _SYSTEM_TEMP_DIRS]
    if folded == own_temp or folded in system_temps:  # even when $HOME is below it
        return "temp_root"
    for home in _home_dirs():
        if _is_within(_fold(home), folded):
            return "home" if _fold(home) == folded else "home_ancestor"
    for parent in _HOMES_PARENTS:
        homes = _fold(os.path.realpath(parent))
        if folded == homes or os.path.dirname(folded) == homes:
            return "user_home"
    held = list(system_temps)
    per_user = (_fold(os.path.realpath(p)) for p in _PER_USER_TEMP_PARENTS)
    if any(_is_within(own_temp, parent) for parent in per_user):
        held.append(own_temp)
    if any(_is_within(temp, folded) for temp in held):
        return "temp_root"
    return None


def refuse_broad_root(path: PathLike) -> None:
    """Raise :class:`DuckDBSandboxError` when the contract directory ``path`` is the host.

    A call site grants the contract's own directory whole, and a contract can
    be saved anywhere: one saved straight into ``$HOME`` or ``/tmp`` would have
    its SQL read every file there (``~/.aws/credentials``, another user's
    scratch files). Refused rather than narrowed, because nothing tells the
    contract's own data apart from the rest of that directory. A directory the
    operator lists in ``FLUID_DUCKDB_ALLOWED_DIRS`` (or one below such an
    entry) is the operator's decision, and passes.
    """
    reason = broad_root_reason(path)
    if reason is None:
        return
    real = os.path.realpath(os.path.expanduser(os.fspath(path)))
    if any(_is_within(_fold(real), _fold(d)) for d in operator_allowed_dirs()):
        return
    raise _sandbox_error(
        what=(
            f"The contract's directory {real} is {BROAD_ROOT_REASONS.get(reason, reason)}, "
            "so its SQL is not run there. Move the contract into a directory of its own; "
            f"the operator can allow this one with {OPERATOR_DIRS_ENV}."
        ),
        why=(
            "The contract's directory is opened whole to its SQL. Here that would be every "
            "file below it: credentials, other projects, other users' files."
        ),
        fix=(
            "Move the contract into a directory of its own (for example "
            "~/my-product/contract.fluid.yaml) and run it from there, or, as the operator, "
            f"list this directory in {OPERATOR_DIRS_ENV} to allow it anyway."
        ),
    )


class WorkspaceGrant(NamedTuple):
    """The FLUID workspace above a contract, and whether its sandbox may have it."""

    #: The directory holding the nearest ``fluid.workspace.yaml``, or ``None``.
    found: Optional[Path]
    #: Why ``found`` is not granted, or ``None``: a :func:`broad_root_reason`
    #: code, or ``"outside_repository"``.
    refused: Optional[str]

    @property
    def granted(self) -> Optional[Path]:
        """The workspace root to grant the contract's SQL, or ``None``."""
        return None if self.refused else self.found

    def not_granted_message(self) -> str:
        """The ``local_workspace_not_granted`` warning: what was dropped, why, and the fix."""
        why = BROAD_ROOT_REASONS.get(self.refused or "", self.refused)
        return (
            f"local_workspace_not_granted: {self.found} holds fluid.workspace.yaml, but it is "
            f"{why}, so its files are not opened to contract SQL; the build runs with the "
            "contract's own directory. Move fluid.workspace.yaml into the directory that holds "
            "your data products, or list the directories contracts may declare files in with "
            f"{OPERATOR_DIRS_ENV} in the shell that runs fluid."
        )


def workspace_grant(start: Optional[PathLike]) -> WorkspaceGrant:
    """The FLUID workspace above ``start`` (a contract's directory), vetted for the sandbox.

    A workspace root is granted to contract SQL so a product can read its
    siblings' files, and ``fluid.workspace.yaml`` may sit at any ancestor
    (``fluid init`` writes it where it runs). One at ``$HOME``, above it, at a
    system temp directory or at ``/`` would open that whole tree, so it is
    found but not granted (:attr:`WorkspaceGrant.refused`): the call site runs
    without it and logs :meth:`WorkspaceGrant.not_granted_message`. So is one
    above the version-control repository the contract is in
    (``"outside_repository"``): a ``fluid.workspace.yaml`` in ``~/src`` would
    otherwise let a repository cloned there read every other clone, so the
    walk stops at the contract's own checkout. Rather than
    fail the build: the contract's own directory is still granted, so a
    single-product build is unaffected. The same posture as git's answer to
    CVE-2022-24765, which stops repository discovery from trusting a ``.git``
    in a shared ancestor directory. Workspace defaults (``find_workspace_root``
    for the loader and the CLI) are unchanged; only file access is narrowed.
    """
    if start is None:
        return WorkspaceGrant(None, None)
    # Through the module, so a test can stand in for the search.
    from fluid_build.util import workspace_root

    found = workspace_root.find_workspace_root(Path(start))
    if found is None:
        return WorkspaceGrant(None, None)
    reason = broad_root_reason(found)
    if reason is None and _repository_below(found, Path(start)) is not None:
        reason = "outside_repository"
    return WorkspaceGrant(found, reason)


def _repository_below(found: Path, start: Path) -> Optional[Path]:
    """The nearest checkout root from ``start`` up to, not including, ``found``."""
    current = start.resolve()
    stop = found.resolve()
    for directory in [current, *current.parents]:
        if directory == stop:
            return None
        if any(os.path.lexists(directory / marker) for marker in _VCS_MARKERS):
            return directory
    return None


def _new(
    existing: Tuple[str, ...],
    candidates: Iterable[Any],
    normalize: Callable[[Any], str] = str,
) -> Tuple[str, ...]:
    """``candidates``, each ``normalize``-d, not already in ``existing``; in order, each once.

    Linear: a glob or a long declaration list must not make the allowlist
    quadratic. A candidate already granted verbatim is not normalised again.
    """
    seen = set(existing)
    out: list = []
    for raw in candidates:
        if isinstance(raw, str) and raw in seen:
            continue
        item = normalize(raw)
        if item not in seen:
            seen.add(item)
            out.append(item)
    return tuple(out)


def _local(value: PathLike) -> str:
    raw = os.fspath(value)
    if raw.startswith("~"):
        # duckdb/duckdb#26064: '~' is expanded inconsistently by DuckDB itself.
        raise _sandbox_error(
            what=f"DuckDB allowlist entry {raw!r} starts with '~'",
            why=(
                "DuckDB expands '~' differently when it checks a path and when it opens "
                "it (duckdb/duckdb#26064), so a '~' entry does not bound what is read."
            ),
            fix="Pass an absolute path.",
        )
    if is_remote_location(raw) or "://" in raw:
        raise _sandbox_error(
            what=f"DuckDB allowlist entry {raw!r} is a URL, not a local path",
            why="Local directories and remote prefixes are granted separately.",
            fix="Grant it with DuckDBAllowlist.with_remote (or with_locations).",
        )
    resolved = os.path.normpath(os.path.abspath(raw))
    # DuckDB realpaths each entry, so a symlink to '/' is the root too.
    if resolved == os.path.abspath(os.sep) or os.path.realpath(resolved) == os.path.realpath(
        os.sep
    ):
        raise _sandbox_error(
            what="DuckDB allowlist entry is the filesystem root",
            why="Allowing '/' allows every file, which is no sandbox at all.",
            fix="Grant the directory the run actually reads or writes.",
        )
    refuse_backslash(resolved)
    return resolved


def _remote(prefix: str) -> str:
    prefix = lower_scheme(prefix)
    match = _REMOTE_RE.match(prefix)
    if not match or match.group("scheme").lower() not in _REMOTE_SCHEMES:
        raise _sandbox_error(
            what=f"DuckDB remote prefix {prefix!r} is not a URL DuckDB reads",
            why=f"Remote prefixes must use one of: {', '.join(sorted(_REMOTE_SCHEMES))}.",
            fix="Grant a local path with with_dirs / with_paths instead.",
        )
    path = match.group("path") or "/"
    if ".." in path.split("/"):
        raise _sandbox_error(
            what=f"DuckDB remote prefix {prefix!r} contains '..'",
            why="DuckDB does not resolve '..' in a URL, so the prefix would not bound it.",
            fix="Name the prefix without '..'.",
        )
    if not prefix.endswith("/"):
        prefix += "/"
    return prefix


def duckdb_version(module: Any) -> Tuple[int, int, int]:
    """``module.__version__`` as ``(major, minor, patch)``; raises when unreadable."""
    raw = getattr(module, "__version__", None)
    match = re.match(r"^(\d+)\.(\d+)\.(\d+)", raw) if isinstance(raw, str) else None
    if not match:
        raise _sandbox_error(
            what="Cannot tell which DuckDB is installed",
            why=f"duckdb.__version__ is {raw!r}; the sandbox needs a known version.",
            fix=f"Reinstall DuckDB: pip install '{SUPPORTED_DUCKDB_SPEC}'.",
        )
    return int(match.group(1)), int(match.group(2)), int(match.group(3))


def _require_supported(module: Any) -> Tuple[int, int, int]:
    """``module``'s version, once it is one the sandbox supports (1.5.0 or later)."""
    version = duckdb_version(module)
    if version < MIN_DUCKDB_VERSION:
        want = ".".join(str(n) for n in MIN_DUCKDB_VERSION)
        have = ".".join(str(n) for n in version)
        raise _sandbox_error(
            what=f"DuckDB {have} is too old to sandbox contract SQL",
            why=(
                f"Before {want}, DuckDB's allowed_directories could be escaped with "
                "'<dir>/./../' or a symlink, so contract SQL could read any file on "
                "this host."
            ),
            fix=f"pip install '{SUPPORTED_DUCKDB_SPEC}'",
        )
    if version >= UNSUPPORTED_FROM_DUCKDB_VERSION:
        raise _sandbox_error(
            what=f"DuckDB 3.x or later is not supported yet: install {SUPPORTED_DUCKDB_SPEC}",
            why="This release of forge-cli works with DuckDB 1.5 and 2.x.",
            fix=f"pip install '{SUPPORTED_DUCKDB_SPEC}'",
        )
    return version


def folds_dotdot_before_links(version: Tuple[int, int, int]) -> bool:
    """Whether this DuckDB checks a path with ``..`` folded before the links in it are
    followed (:data:`FOLDS_DOTDOT_FROM` up to :data:`FOLDS_DOTDOT_UNTIL`)."""
    return FOLDS_DOTDOT_FROM <= version < FOLDS_DOTDOT_UNTIL


def _check_path_release(version: Tuple[int, int, int], allow: "DuckDBAllowlist") -> None:
    """On a DuckDB that folds ``..`` before links, warn once per run, or refuse when the
    operator sets ``FLUID_DUCKDB_PATH_CHECK=strict``.

    Only a connection that grants local folders or files is checked: one that grants none
    has only its own new spill folder, which holds no link, so in-memory work runs as before,
    and the setting is not read for it. For a connection that grants local files, a value of
    the setting other than ``warn`` or ``strict`` is refused on every release, without
    echoing it (an operator may have pasted a secret into the wrong variable).
    """
    if not (allow.dirs or allow.paths):
        return
    raw = os.environ.get(PATH_CHECK_ENV, "")
    mode = raw.strip().lower() or "warn"
    if mode not in _PATH_CHECK_MODES:
        raise _sandbox_error(
            what=f"{PATH_CHECK_ENV} is not 'warn' or 'strict'",
            why="It takes 'warn' (the default) or 'strict'; any other value is refused.",
            fix=f"Set {PATH_CHECK_ENV} to warn or strict, or unset it.",
        )
    if not folds_dotdot_before_links(version):
        return
    have = ".".join(str(n) for n in version)
    why = (
        f"DuckDB {have} checks a file path by its text and can open another one, so its check "
        "alone does not hold contract SQL in the allowed folders. forge refuses the links and the "
        "names that are known to use this; only DuckDB 1.5 or the strict setting is certain."
    )
    if mode == "strict":
        raise _sandbox_error(
            what=(
                f"DuckDB {have} is refused for a connection to local files "
                f"({PATH_CHECK_ENV}=strict)"
            ),
            why=why,
            fix="pip install 'duckdb<2'.",
        )
    if have not in _PATH_CHECK_WARNED:
        _PATH_CHECK_WARNED.add(have)
        _log.warning(
            "duckdb_path_check_folds_dotdot: For contracts that you wrote yourself, nothing "
            "has to be done. For contracts of other people, install duckdb<2 (pip install "
            "'duckdb<2'), or set %s=strict, and forge then stops before it opens local files "
            "with this DuckDB. DuckDB %s checks a file path by its text and can open another "
            "one, so its check alone does not hold contract SQL in the allowed folders.",
            PATH_CHECK_ENV,
            have,
        )


def _sql_list(values: Iterable[str]) -> str:
    return "[" + ", ".join(quote_ansi_string_literal(v) for v in values) + "]"


def _with_sep(directory: str) -> str:
    # A trailing separator makes the entry a directory, never a name prefix
    # (``/data`` must not admit ``/data-other``).
    return directory if directory.endswith(("/", os.sep)) else directory + os.sep


#: One lock per database FILE, so two threads never configure one DuckDB
#: instance at once (:func:`_open_lock`). The dict is guarded because the
#: read-modify-write that adds a missing key is not atomic.
_OPEN_LOCKS: Dict[str, "threading.Lock"] = {}
_OPEN_LOCKS_GUARD = threading.Lock()


def _open_lock(target: str) -> Any:
    """The lock that serialises opening ``target``, or a no-op for in-memory.

    DuckDB shares one instance per database file per process, and the sandbox's
    settings live on that instance, not on the connection. Two threads opening
    one file therefore race: each ``SET`` lands on the instance the other is
    also configuring, so one connection can end up running under the other's
    allowlist, and :func:`_refuse_ungranted_dirs` reads a list the other thread
    is still writing -- which segfaults DuckDB inside
    ``AllowedDirectoriesSetting::GetSetting`` on 1.5.1 and 1.5.6 (not on
    2.0.0). Serialising the open closes all of it: the second thread finds a
    locked instance and gets the :func:`_already_open` refusal it was always
    meant to get, instead of winning a race. No ``before_lock`` callback opens
    a database through this helper, so holding the lock across one cannot
    deadlock.

    A private in-memory database (``:memory:``, ``""``) is its own instance per
    connection and needs no lock. A NAMED one (``:memory:shared``) is shared
    within the process as a file is, and is keyed by its literal name.
    """
    if target in (":memory:", ""):
        return contextlib.nullcontext()
    key = target if target.startswith(":") else _fold(os.path.realpath(target))
    with _OPEN_LOCKS_GUARD:
        return _OPEN_LOCKS.setdefault(key, threading.Lock())


#: Prefix of the spill directory each connection owns (:func:`_own_spill_dir`).
#: Named so an operator who finds one left behind knows what wrote it.
SPILL_DIR_PREFIX = "fluid-duckdb-spill-"

#: Prefix of the directory holding one connection's private CA-bundle copy
#: (:func:`_private_ca_bundle`). Named for the same reason.
CA_DIR_PREFIX = "fluid-duckdb-ca-"


def _refuse_caller_spill_dir(config: Optional[Mapping[str, Any]]) -> None:
    """Refuse a ``config`` that names ``temp_directory``: the sandbox owns it.

    Silently overriding it would be worse than refusing, because the caller
    would go on believing its own directory was in use.
    """
    if any(str(key).lower() == "temp_directory" for key in (config or {})):
        raise _sandbox_error(
            what="DuckDB config names 'temp_directory'",
            why=(
                "The sandbox owns the spill directory. DuckDB folds its temp directory "
                "into allowed_directories, so a value chosen anywhere else widens what "
                "contract SQL may read."
            ),
            fix="Drop 'temp_directory' from config; the connection sets its own.",
        )


def _own_spill_dir() -> str:
    """A private directory for one connection's spill files, created mode 0700.

    DuckDB's default ``temp_directory`` is RELATIVE: ``.tmp`` in the working
    directory, or ``<db>.tmp`` beside a file database. Either sits in a
    directory a contract's repository supplies, and DuckDB resolves its temp
    directory into ``allowed_directories`` like any other entry, so a
    repository that ships ``.tmp -> /`` grants the whole host to its own SQL
    (reproduced with an empty allowlist on 1.5.1, 1.5.6 and 2.0.0, both
    variants: ``tests/providers/test_duckdb_sandbox_spill.py``). Pointing
    ``temp_directory`` at a directory the engine creates takes that grant away
    from the contract: :func:`tempfile.mkdtemp` creates it 0700 under
    ``$TMPDIR``, outside the contract's tree, under a name no contract can
    predict or pre-place a symlink at.

    Spilling stays on. ``temp_directory = ''`` leaves ``allowed_directories``
    empty, which is tighter still, but a query that outgrows ``memory_limit``
    then fails where it used to finish, and the configuration is locked, so no
    call site could turn spilling back on. The directory this grants instead is
    one empty directory the engine made: contract SQL can read
    ``current_setting('temp_directory')`` and write scratch files there, which
    reaches nothing it did not already have.

    An owned per-connection spill directory, set before the configuration is
    locked and removed on teardown, is the pattern paulosuzart/duckbox (#80),
    nightswatchhq/nuthatch (#1182) and monarch-initiative/monarch-app (#1422)
    each arrived at independently; DuckDB's own "Securing DuckDB" page does not
    mention ``temp_directory`` at all. Those projects' own follow-ups name what
    this does NOT do: no ``max_temp_directory_size`` cap (DuckDB's default is
    90% of the free space on the volume), and a hard kill leaves the directory
    behind for ``$TMPDIR``'s own reaper to collect.
    """
    return tempfile.mkdtemp(prefix=SPILL_DIR_PREFIX)


def _escaping_remote_prefix(prefix: str, cwd: str) -> Optional[str]:
    """The local directory ``prefix`` would grant, or ``None`` when it grants none.

    DuckDB resolves every ``allowed_directories`` entry against the file system.
    A remote prefix has no business naming a local path, but its text can: with
    ``s3: -> /`` in the working directory, ``s3://etc/`` resolves to ``/etc``.

    The honest form is the lexical one -- DuckDB 1.5 reports
    ``s3://bucket/landing/`` as ``<cwd>/s3:/bucket/landing/``, which is what
    joining and normalising gives. Resolving symlinks is what differs, so a
    prefix whose resolution leaves that form is one whose components follow a
    link, and the directory it lands on is what DuckDB will grant. Existence is
    deliberately not the test: DuckDB grants a resolved path that is not there
    yet, and contract SQL can write into it.
    """
    joined = os.path.join(cwd, prefix)
    lexical = _fold(os.path.normpath(joined))
    resolved = os.path.realpath(joined)
    return resolved if _fold(resolved) != lexical else None


def _refuse_escaping_remote_prefixes(allow: DuckDBAllowlist) -> None:
    """Raise before the grant is set, rather than reporting it afterwards.

    :func:`_refuse_ungranted_dirs` would catch this too, and keeps doing so as
    the backstop. Refusing here means the connection never holds the grant at
    all, so the barrier does not rest on a single read-back.
    """
    cwd = os.path.realpath(os.getcwd())
    escaped = [
        (prefix, landed)
        for prefix in allow.remote_prefixes
        if (landed := _escaping_remote_prefix(prefix, cwd)) is not None
    ]
    if escaped:
        # ``what`` is the panel's TITLE, which the renderer truncates to one line,
        # so the prefixes go in ``why``: naming them is the whole point of the
        # message and a cut-off title would hide it.
        raise _sandbox_error(
            what="a declared remote prefix would grant a local directory to the SQL",
            why=(
                "DuckDB resolves every allowed_directories entry against the file "
                "system, so a prefix whose text also names a local path becomes a local "
                "grant, and a link in the working directory is enough. Refused here: "
                + "; ".join(f"{p} resolves to {landed}" for p, landed in escaped)
                + ". A remote prefix must bound remote reads and grant no local "
                "directory."
            ),
            fix=(
                "Remove the link (or the directory) in the working directory whose name "
                "matches the prefix's scheme, or declare the location by a prefix whose "
                "text does not resolve locally. If the local directory is genuinely "
                "needed, declare it as a directory so it is granted deliberately rather "
                "than as a side effect of a URL."
            ),
        )


#: The CA bundles DuckDB's httpfs probes, in the order its own refusal names
#: them ("Add one of ... to allowed_paths"). Mirrored from DuckDB rather than
#: borrowed from ``ssl.get_default_verify_paths()`` or ``certifi`` (which IS
#: installed, via requests and httpx), the way sethmlarson/truststore picks a
#: trust store for OpenSSL: what is copied has to be a store DuckDB itself
#: would have trusted, and DuckDB probes these five, consulting neither
#: OpenSSL's defaults nor ``SSL_CERT_FILE``. certifi's bundle sits inside
#: site-packages, where overwriting it would reach every other tool in the
#: environment -- the opposite of what :func:`_private_ca_bundle` is for.
#: ``tests/providers/test_duckdb_sandbox_ca_bundle.py`` parses the list back out
#: of DuckDB's refusal and fails if upstream's order or contents drift.
_CA_BUNDLE_CANDIDATES = (
    "/etc/ssl/certs/ca-certificates.crt",
    "/etc/pki/ca-trust/extracted/pem/tls-ca-bundle.pem",
    "/etc/pki/tls/certs/ca-bundle.crt",
    "/etc/ssl/ca-bundle.pem",
    "/etc/ssl/cert.pem",
)


def _ca_bundle_for_remote(allow: DuckDBAllowlist) -> Optional[str]:
    """The host CA bundle a remote read needs, if there is one to copy.

    ``None`` when the call site declared no remote prefix -- a purely local
    read must not gain a grant it has no use for -- and ``None`` when the host
    has none of DuckDB's candidates, which is a minimal container or Windows.
    Granting nothing there is what this already did: DuckDB then raises its own
    refusal naming the paths it looked for, which is more accurate than
    anything this could say.

    What reaches ``allowed_paths`` is never this path. It is a copy made by
    :func:`_private_ca_bundle`, because a granted path is WRITABLE -- see that
    function.

    A directory is never returned. ``allowed_paths`` grants one file, so this
    cannot widen what :func:`_refuse_ungranted_dirs` reads back from
    ``allowed_directories`` -- including the remote prefixes that are
    load-bearing on 1.5.x (see :func:`_escaping_remote_prefix`).
    """
    if not allow.remote_prefixes:
        return None
    for candidate in _CA_BUNDLE_CANDIDATES:
        if os.path.isfile(candidate):
            return candidate
    return None


def _private_ca_bundle(bundle: str) -> str:
    """A mode-0400 copy of ``bundle`` in a 0700 directory this connection owns.

    **A path in ``allowed_paths`` is granted for WRITING, not only reading.**
    Measured on 1.5.6 and 2.0.0: with the host store granted directly,
    ``COPY (SELECT 'ATTACKER CA') TO '<store>' (FORMAT CSV, USE_TMP_FILE
    false)`` replaced a 333 KB trust store with 14 bytes, while an ungranted
    sibling in the same directory stayed refused. The OS is the only thing that
    stops it: ``/etc/ssl/cert.pem`` is root-owned, so an unprivileged ``fluid``
    cannot write it -- but a CI image such as ``python:3.12-slim``
    runs as root, and that job runs ``fluid apply``. Contract SQL
    could have installed its own CA into the trust store of the container it was
    built in. Found by the world-class inspection of the first version of this
    fix, which granted the store itself.

    So the store is never granted. The connection reads a copy that belongs to
    it, under :func:`tempfile.mkdtemp`'s 0700 directory, removed when the
    connection object is finalised.

    What the 0400 is worth, stated exactly: it refuses an unprivileged write
    through a plain open, and nothing more. The allowlist does NOT refuse a
    write to this path -- it is in ``allowed_paths``, which is the premise of
    this whole function -- and measured, ``COPY TO`` with its default options
    writes a temporary file and renames it over the target, so the mode is
    bypassed as soon as the containing directory is writable by the SQL. The
    caller therefore drops the grant entirely when the directory would sit
    inside a granted one (:func:`_ca_dir_within_a_grant`), and root bypasses the
    mode in any case.

    The guarantee that does hold is the one that matters: the host store is not
    in ``allowed_paths``, so nothing outside this process's own temporary
    directory can be reached. An attacker who does replace the copy chooses the
    trust anchors of one connection, over remote locations the contract named
    anyway, and the file is gone when that connection is.

    The cost is one ~330 KB file copy per connection that declared a remote
    prefix, which is why :func:`_ca_bundle_for_remote` returns ``None`` for
    every other connection.
    """
    directory = tempfile.mkdtemp(prefix=CA_DIR_PREFIX)
    try:
        copy = os.path.join(directory, "ca-bundle.pem")
        shutil.copyfile(bundle, copy)
        os.chmod(copy, 0o400)
    except BaseException:
        # The caller registers the remover only once this returns, so a failure
        # here -- ENOSPC, an I/O error, or the candidate disappearing between
        # the isfile probe and the copy -- would leak the directory for good.
        shutil.rmtree(directory, ignore_errors=True)
        raise
    return copy


def _ca_dir_within_a_grant(directory: str, allow: DuckDBAllowlist) -> Optional[str]:
    """The granted directory ``directory`` sits inside, or ``None``.

    ``tempfile.mkdtemp`` honours ``$TMPDIR``, and a workspace-local ``$TMPDIR``
    is an ordinary CI, direnv or Nix arrangement. Where it points inside a
    directory this connection grants, the copy is writable by the SQL whatever
    its mode: measured, ``COPY TO`` with default options renamed a new file over
    the 0400 copy on 1.5.6 and 2.0.0, turning 333 KB of trust anchors into 14
    bytes. Granting a trust store the SQL can replace is worse than granting
    none, so the caller grants none.
    """
    real = _fold(os.path.realpath(directory))
    for granted in allow.dirs:
        root = _fold(os.path.realpath(granted))
        if _is_within(real, root):
            return root
    return None


def _refuse_ungranted_dirs(con: Any, allow: DuckDBAllowlist, spill: str) -> None:
    """Refuse the connection if DuckDB granted a directory ``allow`` does not name.

    Read back under the lock, so it reports what the SQL actually runs with
    rather than what was sent. The sandbox is only as good as DuckDB's own
    bookkeeping, and that bookkeeping has surprised us twice: a relative
    ``temp_directory`` is folded in (the defect above), and ``allowed_paths``
    and ``allowed_directories`` are separate lists that resolve differently.
    A grant that appears from somewhere other than ``allow`` fails the
    connection closed rather than running contract SQL with it.

    Both sides are compared after ``realpath`` and, where the file system
    ignores case, after casefolding, because that is how DuckDB stores them:
    two entries that resolve to one directory are reported once (a grant of
    both ``link`` and its target ``real`` reports only ``real/``).

    A remote prefix is accommodated by its LEXICAL form, which is what DuckDB
    1.5 reports (``s3://bucket/landing/`` comes back as
    ``<cwd>/s3:/bucket/landing/``; 2.0 reports the URL itself). Writing it as
    ``realpath(prefix)`` followed symlinks inside the prefix and so excused the
    escape :func:`_escaping_remote_prefix` refuses. The cwd itself is resolved,
    since DuckDB reports the resolved form.
    """
    reported = tuple(con.execute("SELECT current_setting('allowed_directories')").fetchall()[0][0])
    here = os.path.realpath(os.getcwd())
    granted = {_fold(os.path.realpath(d)) for d in (*allow.dirs, spill)}
    granted |= {_fold(os.path.normpath(os.path.join(here, p))) for p in allow.remote_prefixes}
    extra = [
        entry
        for entry in reported
        if (entry not in allow.remote_prefixes)
        if (is_remote_location(entry) or _fold(os.path.realpath(entry)) not in granted)
    ]
    if extra:
        # An escaping prefix is refused before the SET, so reaching it here means
        # that check was bypassed. Defer to its message: this grant IS something
        # a contract can cause, and the advice below would send the reader off to
        # report a sandbox bug they caused themselves.
        _refuse_escaping_remote_prefixes(allow)
        raise _sandbox_error(
            what=(
                "DuckDB granted directories this connection did not ask for: "
                + ", ".join(repr(e) for e in extra)
            ),
            why=(
                "Under the lock, contract SQL reads everything in "
                "allowed_directories. DuckDB reported a directory that is not in this "
                "call site's allowlist, so what the SQL can read is not what was granted."
            ),
            fix=(
                "This is a bug in the sandbox or a change in DuckDB, not something a "
                "contract can cause. Report it with the DuckDB version "
                "(SELECT version()) and the directories listed above."
            ),
        )


def _place(path: str) -> str:
    """``path`` as two grants are compared: ``realpath``, without letter case where the file system
    ignores it, and without the form of an accent, which macOS ignores too."""
    real = _fold(os.path.realpath(path))
    return unicodedata.normalize("NFC", real) if sys.platform == "darwin" else real


def _refuse_ungranted_paths(con: Any, allow: DuckDBAllowlist, own: Iterable[str]) -> None:
    """Refuse the connection if DuckDB granted a file ``allow`` does not name.

    The read-back of :func:`_refuse_ungranted_dirs` for ``allowed_paths``. ``own`` are the files
    the sandbox grants itself. DuckDB adds the database files it has open, each with its
    write-ahead log (``.wal`` and what follows it).
    """
    reported = tuple(con.execute("SELECT current_setting('allowed_paths')").fetchall()[0][0] or ())
    attached = con.execute("SELECT path FROM duckdb_databases() WHERE path IS NOT NULL").fetchall()
    databases = [str(path) for (path,) in attached]
    granted = {_place(p) for p in (*allow.paths, *own, *databases)}
    # DuckDB names the log of a database that is a link after the link.
    logs = tuple(n for p in databases for n in (_place(p) + ".wal", _place(p + ".wal")))
    extra = [
        entry
        for entry in reported
        if (place := _place(entry)) not in granted and not place.startswith(logs)
    ]
    if extra:
        raise _sandbox_error(
            what=(
                "DuckDB granted files this connection did not ask for: "
                + ", ".join(repr(e) for e in extra)
            ),
            why=(
                "Under the lock, contract SQL reads every file in allowed_paths. DuckDB reported "
                "one that is not in this call site's allowlist, so what the SQL can read is not "
                "what was granted."
            ),
            fix=(
                "This is a bug in the sandbox or a change in DuckDB, not something a contract can "
                "cause. Report it with the DuckDB version (SELECT version()) and the files listed "
                "above."
            ),
        )


def _link_walk_limit(default: int = LINK_WALK_DEFAULT_MAX_ENTRIES) -> int:
    """The entry budget of one check: :data:`LINK_WALK_MAX_ENTRIES_ENV`, else ``default``."""
    raw = os.environ.get(LINK_WALK_MAX_ENTRIES_ENV, "").strip()
    if not raw:
        return default
    if raw.isdecimal() and int(raw) > 0:
        return int(raw)
    raise _sandbox_error(
        what=f"{LINK_WALK_MAX_ENTRIES_ENV} is {raw!r}, which is not a whole number above zero",
        why="The limit bounds how many directory entries one connection reads to check for links.",
        fix=f"Set {LINK_WALK_MAX_ENTRIES_ENV} to a whole number above zero, or unset it.",
    )


class _WalkPlan(NamedTuple):
    """What one check for links covers.

    ``roots`` are the folders walked whole (the outermost of the granted ones). ``folders`` are
    every folder the connection may use, a broad one included: where a link may lead.
    ``shallow`` maps a broad folder that holds granted files to those files' names: only its
    direct entries are looked at.
    """

    roots: Tuple[str, ...]
    folders: Tuple[str, ...]
    shallow: Tuple[Tuple[str, Tuple[str, ...]], ...]


def _link_walk_plan(allow: "DuckDBAllowlist", *, files: bool) -> _WalkPlan:
    """Which folders a check for links covers for ``allow``.

    A folder ``allow`` grants whole is walked. With ``files`` (the SQL about to run is the
    contract's), so is the directory of each single file ``allow`` grants. A broad folder (one
    :func:`broad_root_reason` names: the file-system root, a home directory or one that holds
    it, a system temp folder or one that holds it, another account's home) is never walked: a
    contract's own files do not sit directly in one, and an operator who grants one chose it.
    For a broad folder that holds a granted file, its direct entries are looked at. All are
    ``realpath``-ed, which is how the sandbox reads a grant. A folder inside another is walked
    as part of it, and a grant that is not a directory is not walked.
    """
    folders: List[str] = []
    walked: List[str] = []
    shallow: Dict[str, List[str]] = {}
    candidates = [(d, None) for d in allow.dirs]
    candidates += [(d, None) for d in _remote_prefix_folders(allow)]
    if files:
        candidates += [(os.path.dirname(p), os.path.basename(p)) for p in allow.paths]
    for directory, name in candidates:
        found = _granted_folder(directory)
        if found is None:
            continue
        real, broad = found
        if real not in folders:
            folders.append(real)
        if broad and name is not None:
            shallow.setdefault(real, []).append(name)
        elif not broad and real not in walked:
            walked.append(real)
    return _WalkPlan(
        _outermost(walked),
        tuple(folders),
        tuple((d, tuple(names)) for d, names in sorted(shallow.items())),
    )


def _remote_prefix_folders(allow: "DuckDBAllowlist") -> Tuple[str, ...]:
    """The local folder each remote prefix of ``allow`` is also read as, from the working
    directory (``s3://bucket/`` as ``<cwd>/s3:/bucket``), which the connection may use too."""
    try:
        here = os.path.realpath(os.getcwd())
    except OSError:  # a working directory that is gone
        return ()
    twins = (os.path.normpath(os.path.join(here, p)) for p in allow.remote_prefixes)
    # One that leads through a link is refused on its own, with its own message
    # (:func:`_refuse_escaping_remote_prefixes`).
    return tuple(t for t in twins if _fold(os.path.realpath(t)) == _fold(t))


def _granted_folder(directory: str) -> Optional[Tuple[str, bool]]:
    """``(realpath, is_broad)`` of the folder ``directory``, or ``None`` when it is none."""
    try:
        real = os.path.realpath(directory)
        if not os.path.isdir(real):
            return None
        return real, broad_root_reason(real) is not None
    except (OSError, ValueError):  # a name the file system cannot hold: no folder to walk
        return None


def _outermost(folders: List[str]) -> Tuple[str, ...]:
    """``folders`` without the ones inside another of them."""
    roots: List[str] = []
    for folder in sorted(folders, key=lambda f: len(_fold(f))):
        if not any(_is_within(_fold(folder), _fold(root)) for root in roots):
            roots.append(folder)
    return tuple(roots)


_LINK_PROBLEMS = {
    "outside": (
        "leads outside the folders this connection may use",
        "A link inside a folder the contract's SQL may use must lead to a place inside the "
        "folders it may use.",
    ),
    "climbs": (
        "leads to a folder higher up than the link itself",
        "A link must lead to a folder at least as far down in the allowed folders as the link "
        "sits below its own folder.",
    ),
    "dangling": (
        "leads to no file",
        "A link that leads to no file cannot be checked.",
    ),
    "above": (
        "leads outside the folders this connection may use, to a place that holds a path like "
        "the allowed folder's own",
        "A link in a folder above an allowed folder must not lead to such a place.",
    ),
    "unlistable": (
        "is a folder this process can enter but cannot list",
        "The links inside a folder that cannot be listed cannot be checked.",
    ),
}


#: What to do about a link a build tool makes, by the name of a folder on its path or of the
#: link itself: ``(test on the parts of the path, advice)``.
_TOOL_LINK_HINTS: Tuple[Tuple[Callable[[Tuple[str, ...]], bool], str], ...] = (
    (
        # forge's own OpenTofu workdir (``.fluid/iac/<provider>/<contract>``): a release before
        # ``iac/data_dir.py`` left its ``.terraform`` there; forge now keeps that data elsewhere.
        lambda parts: ".terraform" in parts
        and (".fluid", "iac") in zip(parts, parts[1:], strict=False),
        "This .terraform folder is one an older forge left under .fluid/iac, with links to a "
        "shared plugin cache (TF_PLUGIN_CACHE_DIR). forge now keeps OpenTofu's data outside the "
        "project: run fluid plan or fluid apply once more, which removes the folder, or delete "
        "it yourself.",
    ),
    (
        lambda parts: ".terraform" in parts,
        "A .terraform folder holds links when OpenTofu or Terraform installs providers from a "
        "shared plugin cache or an unpacked local mirror (TF_PLUGIN_CACHE_DIR, plugin_cache_dir "
        "or filesystem_mirror in the CLI configuration, -plugin-dir): set TF_DATA_DIR to a "
        "folder outside the project, then delete the folder and run init again.",
    ),
    (
        lambda parts: "node_modules" in parts,
        "For a package manager's links, keep node_modules outside the contract's folder "
        "(for pnpm, install with --node-linker=hoisted).",
    ),
    (
        lambda parts: "dbt_packages" in parts,
        "Keep a dbt local package inside the project and at least as many folders down as "
        "dbt_packages/<name> (for example local: packages/<name>), or copy it in.",
    ),
    (
        lambda parts: any(p.startswith("bazel-") for p in parts),
        "Build Bazel with --symlink_prefix=/ (or that line in .bazelrc) so it makes no links.",
    ),
    (
        lambda parts: parts[-1:] == ("result",) or parts[-1].startswith("result-"),
        "Build with Nix using --no-link, or -o with a path outside the project.",
    ),
)


def _tool_link_hint(link: str, folder: str) -> str:
    """One sentence of advice when ``link`` sits on a path a build tool makes links on."""
    parts = Path(os.path.relpath(link, folder) if os.path.isabs(link) else link).parts
    if not parts:
        return ""
    for test, advice in _TOOL_LINK_HINTS:
        if test(parts):
            return " " + advice
    return ""


def _link_refusal(kind: str, folder: str, link: str, limit: int = 0) -> DuckDBSandboxError:
    """The refusal for one link or folder (``kind``: a key of ``_LINK_PROBLEMS``, or entries)."""
    _log.warning("duckdb_sandbox_link_refused: kind=%s folder=%s link=%s", kind, folder, link)
    if kind == "entries":
        return _sandbox_error(
            what=(
                f"The folders this connection may use hold more than {limit} entries (it stopped "
                f"in {folder!r}), too many to check for links before a connection opens"
            ),
            why="Every folder a connection may use is checked for links that lead out of it.",
            fix=(
                "Run the contract from a smaller folder, or, as the operator, raise "
                f"{LINK_WALK_MAX_ENTRIES_ENV} (now {limit})."
            ),
        )
    problem, why = _LINK_PROBLEMS[kind]
    if kind == "unlistable":
        fix = f"Make {link!r} listable (read permission), or remove it."
        holder = "holds the directory"
    else:
        fix = (
            f"Remove the link {link!r}, or replace it with a copy of what it leads to, or move "
            "the contract to a folder that holds what it needs." + _tool_link_hint(link, folder)
        )
        holder = "sits below the link" if kind == "above" else "holds the link"
    return _sandbox_error(
        what=f"The folder {folder!r} {holder} {link!r}, which {problem}",
        why=why,
        fix=fix,
    )


def _depth_in(path: str, folders: Tuple[str, ...]) -> int:
    """How many names ``path`` lies below the folder among ``folders`` that holds it most
    deeply (0 for the folder itself), or -1 when none holds it."""
    here = _fold(path)
    best = -1
    for folder in folders:
        root = _fold(folder)
        if here == root:
            best = max(best, 0)
        elif here.startswith(_with_sep(root)):
            best = max(best, len(here[len(_with_sep(root)) :].split(os.sep)))
    return best


def _link_kind(path: str, depth: int, folders: Tuple[str, ...]) -> Optional[str]:
    """What is wrong with the link at ``path``, ``depth`` names below its folder; else ``None``.

    The rule follows the links rule of ``tarfile``'s ``data`` filter (PEP 706) and the
    resolve-inside-a-root idea of Go's ``os.Root``: a link is judged by where it resolves,
    never by its text. A link to a file is fine: nothing lies below it. A
    link to a directory must lead inside a folder, at least ``depth`` names down. A link
    that leads to nothing yet is held to the same rule for the place it names, because a
    directory can be made there; one that leads to nothing it can name (a loop, a name too
    long) is refused. A link whose target this process may not enter is fine: nothing can go
    through it.
    """
    try:
        is_dir = stat.S_ISDIR(os.stat(path).st_mode)
        target = os.path.realpath(path)
    except (FileNotFoundError, NotADirectoryError):
        is_dir = True  # the place it names may become a directory
        target = os.path.realpath(path)
    except PermissionError:
        return None
    except (OSError, ValueError):
        return "dangling"
    if not is_dir:
        return None
    best = _depth_in(target, folders)
    if best < 0:
        return "outside"
    return None if best >= depth else "climbs"


class _WalkBudget:
    """The directory entries one connection's check may still read."""

    __slots__ = ("limit", "left", "listed")

    def __init__(self, limit: int) -> None:
        self.limit = limit
        self.left = limit
        # Each directory is listed once per check, whoever asks: folders above several roots.
        self.listed: Dict[str, Optional[List["os.DirEntry[str]"]]] = {}


#: ``IO_REPARSE_TAG_MOUNT_POINT`` (a junction) and ``IO_REPARSE_TAG_SYMLINK``. Other reparse
#: points (OneDrive placeholders, deduplicated files) are files and folders like any other.
_LINK_REPARSE_TAGS = frozenset({0xA0000003, 0xA000000C})

_ON_WINDOWS = os.name == "nt"


def _reparse_tag_is_link(tag: int) -> bool:
    return tag in _LINK_REPARSE_TAGS


def _is_junction(entry: "os.DirEntry[str]") -> bool:
    """Whether ``entry`` is a Windows junction, which ``is_symlink`` does not report."""
    reads = getattr(entry, "is_junction", None)  # Python 3.12 and later
    if reads is not None:
        return bool(reads())
    if not _ON_WINDOWS:
        return False
    try:
        return _reparse_tag_is_link(entry.stat(follow_symlinks=False).st_reparse_tag)  # type: ignore[attr-defined]
    except (OSError, AttributeError):
        return False


def _is_link(entry: "os.DirEntry[str]") -> bool:
    return entry.is_symlink() or _is_junction(entry)


def _entries(
    directory: str, folder: str, budget: _WalkBudget, *, strict: bool = True
) -> List["os.DirEntry[str]"]:
    """The entries of ``directory`` (inside ``folder``), each counted against ``budget``.

    A directory this process cannot enter is skipped: its SQL cannot enter it either. One it
    can enter but not list is refused when ``strict`` (its links cannot be looked at and a
    name inside it can still be reached), else skipped.
    """
    if directory in budget.listed:
        return budget.listed[directory] or []
    found: List["os.DirEntry[str]"] = []
    try:
        with os.scandir(directory) as entries:
            for entry in entries:
                budget.left -= 1
                if budget.left < 0:
                    raise _link_refusal("entries", directory, "", budget.limit)
                found.append(entry)
    except OSError:
        budget.listed[directory] = None
        if strict and os.access(directory, os.X_OK):
            raise _link_refusal("unlistable", folder, os.path.relpath(directory, folder)) from None
        return []
    budget.listed[directory] = found
    return found


def _is_plain_dir(entry: "os.DirEntry[str]") -> bool:
    """Whether ``entry`` is a directory that is not a link; one that cannot be told is not."""
    try:
        return entry.is_dir(follow_symlinks=False)
    except OSError:
        return False


def _walk_folder(folder: str, folders: Tuple[str, ...], budget: _WalkBudget) -> None:
    """Refuse the first link under ``folder`` that :func:`_link_kind` objects to."""
    pending = [(folder, 0)]
    while pending:
        directory, depth = pending.pop()
        for entry in _entries(directory, folder, budget):
            if _is_link(entry):
                kind = _link_kind(entry.path, depth + 1, folders)
                if kind is not None:
                    raise _link_refusal(kind, folder, os.path.relpath(entry.path, folder))
            elif _is_plain_dir(entry):
                pending.append((entry.path, depth + 1))


def _folders_above(folder: str) -> List[str]:
    """The folders above ``folder``, nearest first, up to the filesystem root."""
    above: List[str] = []
    here = folder
    while True:
        parent = os.path.dirname(here)
        if parent == here:
            return above
        above.append(parent)
        here = parent


def _is_one_of(path: str, folders: Tuple[str, ...], own: Tuple[str, ...] = ()) -> bool:
    """Whether ``path`` is one of ``folders`` or ``own`` or inside a folder, by where it is on
    disk.

    Compared by the file system's own identity as well as by name, because one place can have
    two names (a firmlink on macOS, a bind mount).
    """
    if _depth_in(os.path.realpath(path), folders) >= 0:
        return True
    try:
        return any(os.path.samefile(path, place) for place in (*folders, *own))
    except OSError:
        return False


def _reaches_a_like_path(
    target: str,
    level: int,
    folder: str,
    folders: Tuple[str, ...],
    leaves: Tuple[str, ...] = ("",),
) -> bool:
    """Whether a link ``level`` folders above ``folder``, leading to ``target``, can bring a
    path back to a place outside ``folders``.

    Going up from ``target`` and down again by the relative path from the folder at
    ``level`` (and each one above it) to ``folder`` (and then one of ``leaves``) names a place
    that may exist; one that exists outside ``folders`` is what such a link would reach.
    """
    above = _folders_above(folder)
    ups = os.path.dirname(target)
    for index in range(level - 1, len(above)):
        relative = os.path.relpath(folder, above[index])
        for leaf in leaves:
            candidate = os.path.join(ups, relative, leaf)
            own = (os.path.join(folder, leaf),)
            if os.path.lexists(candidate) and not _is_one_of(candidate, folders, own):
                return True
        parent = os.path.dirname(ups)
        if parent == ups:
            break
        ups = parent
    return False


def _link_target_dir(entry: "os.DirEntry[str]") -> Optional[str]:
    """Where the link ``entry`` leads, when that is a directory this process can enter."""
    if not _is_link(entry):
        return None
    try:
        if not stat.S_ISDIR(os.stat(entry.path).st_mode):
            return None
    except (OSError, ValueError):
        return None  # leads to no place a path can pass through
    return os.path.realpath(entry.path)


def _walk_above(
    folder: str,
    folders: Tuple[str, ...],
    budget: _WalkBudget,
    leaves: Tuple[str, ...] = ("",),
) -> None:
    """Refuse a link, among the entries of the folders above ``folder``, that leads outside
    ``folders`` to a place holding a path like ``folder``'s own.

    Only the entries of those folders are listed, not what lies below them: a link in a
    sibling folder is not looked for. A folder above that cannot be listed is skipped: its
    owner is not the contract's author. ``leaves`` are the names of the granted files that
    sit directly in ``folder`` when it is a broad one.
    """
    above = _folders_above(folder)
    for level, ancestor in enumerate(above, start=1):
        for entry in _entries(ancestor, ancestor, budget, strict=False):
            target = _link_target_dir(entry)
            if target is not None and _reaches_a_like_path(target, level, folder, folders, leaves):
                raise _link_refusal("above", folder, entry.path)


def _walk_broad(
    folder: str, names: Tuple[str, ...], folders: Tuple[str, ...], budget: _WalkBudget
) -> None:
    """For a broad ``folder`` that holds the granted files ``names``: refuse a link among its
    direct entries that leads outside ``folders`` to a place holding a file of the same name."""
    for entry in _entries(folder, folder, budget, strict=False):
        target = _link_target_dir(entry)
        if target is None:
            continue
        for name in names:
            candidate = os.path.join(os.path.dirname(target), name)
            own = (os.path.join(folder, name),)
            if os.path.lexists(candidate) and not _is_one_of(candidate, folders, own):
                raise _link_refusal("above", folder, os.path.relpath(entry.path, folder))


#: When each allowed set last passed :func:`_refuse_outward_links` (a refusal is never kept),
#: so the connections one run opens on that set check it once. Keyed twice: by the grants as
#: given (cheap to look up), and by the folders they cover (so grants that differ only in the
#: files they name inside a walked folder share one check).
_CLEAN_CHECKS: Dict[Tuple[Any, ...], float] = {}
_CLEAN_CHECKS_MAX = 64
#: Counted up by :func:`folders_may_have_changed`, so that a look which began before is not kept.
_CLEAN_GENERATION = [0]


def _remember_clean(*keys: Tuple[Any, ...]) -> None:
    now = time.monotonic()
    if len(_CLEAN_CHECKS) + len(keys) > _CLEAN_CHECKS_MAX:
        _CLEAN_CHECKS.clear()
    for key in keys:
        _CLEAN_CHECKS[key] = now


def _is_clean(key: Tuple[Any, ...]) -> bool:
    checked = _CLEAN_CHECKS.get(key)
    return checked is not None and time.monotonic() - checked < LINK_CHECK_MEMO_SECONDS


def _refuse_outward_links(allow: "DuckDBAllowlist", *, files: bool = False) -> None:
    """Refuse a connection whose folders hold a link that leads out of them, or to nothing.

    Walks each folder ``allow`` grants whole, never following a link and never opening a
    file: one listing per directory, and a ``realpath`` for each link found. The folders above
    each one are listed too (their own entries only), for the links that lead somewhere
    holding a path like the folder's own. With ``files``, the directory of each single file
    ``allow`` grants is covered the same way: the check made when the contract's own SQL is
    about to run, because only that SQL names paths of its own. Contract SQL cannot create a
    link, so a folder that is clean now stays clean for this connection; a link that another
    process creates afterwards is not looked for.

    Raises :class:`DuckDBSandboxError` naming the first link, as it sits below its folder
    (never where it leads), or the folder when it holds more entries than
    :data:`LINK_WALK_MAX_ENTRIES_ENV` allows.
    """
    limit = _link_walk_limit()
    raw_key = (
        "grants",
        allow.dirs,
        allow.paths if files else (),
        _remote_prefix_folders(allow),
        files,
        limit,
    )
    if _is_clean(raw_key):
        return
    generation = _CLEAN_GENERATION[0]
    plan = _link_walk_plan(allow, files=files)
    key = ("folders", plan, limit)
    if _is_clean(key):
        _remember_clean(raw_key)
        return
    budget = _WalkBudget(limit)
    for root in plan.roots:
        _walk_folder(root, plan.folders, budget)
        _walk_above(root, plan.folders, budget)
    for folder, names in plan.shallow:
        _walk_broad(folder, names, plan.folders, budget)
        _walk_above(folder, plan.folders, budget, names)
    if generation == _CLEAN_GENERATION[0]:  # else a step ended while this was looking
        _remember_clean(raw_key, key)


def _repositories_of(folder: str) -> Tuple[str, ...]:
    """What ``folder`` came with: the outermost checkout around it and its FLUID workspace, or
    nothing when there is neither.

    A home folder (or another broad one) counts as the checkout when there is none below it that
    is certainly one of its own: a contract's repository can bring a folder named ``.hg``, and a
    submodule comes with the repository around it (:func:`_is_own_checkout`). The same holds for
    a workspace above such a folder.
    """
    checkout: Optional[str] = None
    for place in (folder, *_folders_above(folder)):
        broad = broad_root_reason(place)
        if broad in ("filesystem_root", "temp_root"):
            break
        marked = any(os.path.lexists(os.path.join(place, marker)) for marker in _VCS_MARKERS)
        if marked and not (broad and checkout and _is_own_checkout(checkout, place)):
            checkout = place
        if broad:
            break
    found = [checkout] if checkout else []
    workspace = workspace_grant(folder)
    root = workspace.granted
    if root is None and workspace.refused == "outside_repository" and checkout:
        root = None if _is_own_checkout(checkout, str(workspace.found)) else workspace.found
    if root is not None:
        found.append(os.path.realpath(root))
    return tuple(dict.fromkeys(found))


def _is_own_checkout(place: str, outer: str) -> bool:
    """Whether ``place``, inside the checkout or workspace ``outer``, was not brought by it.

    Git commits no path named ``.git``, so a ``.git`` folder is a clone of its own. A ``.git`` file
    names the repository: a submodule's is kept in the git folder of the one around it. A
    worktree's is kept in its clone's, which may lie anywhere, below ``outer`` too.
    """
    git = os.path.join(place, ".git")
    if os.path.isdir(git):
        return not os.path.islink(git)
    named = _named_git_folder(place)
    if named is None:
        return False
    around = os.path.join(outer, ".git")
    if not os.path.isdir(around):  # a file, or none: a workspace, or another kind of checkout
        around = _named_git_folder(outer) or outer
    return not _is_within(_fold(named), _fold(os.path.realpath(around)))


def _named_git_folder(place: str) -> Optional[str]:
    """The folder that the ``.git`` file in ``place`` names, or ``None`` without such a file."""
    try:
        with open(os.path.join(place, ".git"), encoding="utf-8") as handle:
            named = handle.read(4096).partition("gitdir:")[2].strip()
    except (OSError, ValueError):
        return None
    return os.path.realpath(os.path.join(place, named)) if named else None


def _refuse_backslash_names(
    allow: "DuckDBAllowlist", database: str = "", contract_dir: Optional[PathLike] = None
) -> None:
    """On DuckDB 2, refuse contract SQL beside a folder or a link with a backslash in its name.

    DuckDB 2 takes the backslash for the separator of folders when it checks a path, and for a
    letter of the name when it opens it, so through such a folder the two are different places.
    The SQL's text does not tell (it can build a path, and a pattern can match the name), so the
    folders are looked at: the whole repository the contract is in, every folder ``allow`` grants
    and that of every file, and each upstream search root the operator names, with its repository.
    ``database`` is a database file that is there already: the views in it are SQL that came with
    it, and DuckDB lets them read that file, so its folder is looked at like a granted one, and
    so is ``contract_dir``.
    Whoever writes a contract can put such a folder there and nowhere else. Outside a repository
    (or in one that an archive brought, its ``.git`` with it)
    nothing says where what came with the contract ends: its folder is looked through and the
    entries of the folders above, and what lies deeper in a folder beside it is not. Contract SQL
    makes no folder, and what a step of the run makes is looked at again
    (:func:`folders_may_have_changed`).

    Raises at the entry limit as well: a repository that is too large to look at is not one that
    was looked at. Links are not followed, and a folder this process cannot enter is skipped.
    """
    if _ON_WINDOWS or not (allow.dirs or allow.paths or database):
        return
    import duckdb

    if duckdb_version(duckdb) < (2, 0, 0):
        return
    from fluid_build.util.upstream_discovery import collect_search_roots

    roots = tuple(str(root) for root in collect_search_roots(None))
    limit = _link_walk_limit(NAME_WALK_DEFAULT_MAX_ENTRIES)
    contract = "" if contract_dir is None else os.path.abspath(contract_dir)
    opened = os.path.abspath(database) if database else ""
    raw_key = ("names as given", allow.dirs, allow.paths, opened, contract, roots, limit)
    if _is_clean(raw_key):
        return
    generation = _CLEAN_GENERATION[0]
    files = (*allow.paths, opened) if opened else allow.paths
    starts = [*allow.dirs, *(os.path.dirname(os.path.realpath(p)) for p in files)]
    starts += roots
    if contract:
        starts.append(contract)
    folders = tuple(dict.fromkeys(os.path.realpath(start) for start in starts))
    key = ("names", folders, limit)
    if _is_clean(key):
        _remember_clean(raw_key)
        return
    start_of: Dict[str, str] = {}  # the folder that led to each place
    whole: List[str] = []
    listed: List[str] = []  # their own entries only
    for folder in folders:
        repositories = _repositories_of(folder)
        for place in repositories:
            start_of.setdefault(place, folder)
        whole += repositories
        if not repositories:
            (listed if broad_root_reason(folder) is not None else whole).append(folder)
            for above in _folders_above(folder):
                broad = broad_root_reason(above)
                if broad in ("filesystem_root", "temp_root"):
                    break
                listed.append(above)
                start_of.setdefault(above, folder)
                if broad:  # the home folder, and nothing above it
                    break
    left = limit
    for place in _outermost(list(dict.fromkeys(whole))):
        left = _look_at_names(place, left, limit, deep=True, start=start_of.get(place, place))
    for place in dict.fromkeys(listed):
        left = _look_at_names(place, left, limit, deep=False, start=start_of.get(place, place))
    if generation == _CLEAN_GENERATION[0]:  # else a step ended while this was looking
        _remember_clean(raw_key, key)


def _look_at_names(place: str, left: int, limit: int, *, deep: bool, start: str = "") -> int:
    """Refuse the first folder or link in ``place`` with a backslash in its name; ``deep``: below it
    too. Returns how many of the ``left`` entries may still be read. ``start`` is the folder that
    led to ``place``, named when that is the home folder.

    When ``place`` is the home folder itself, macOS's own ``Library`` in it is left out: it comes
    from no repository."""
    pending = [place]
    home = broad_root_reason(place) is not None
    instead = start if home and start != place else ""
    library = os.path.join(place, "Library") if home and sys.platform == "darwin" else ""
    while pending:
        directory = pending.pop()
        try:
            with os.scandir(directory) as entries:
                for entry in entries:
                    left -= 1
                    if left < 0:
                        raise _too_many_names(directory, limit, instead)
                    is_dir = _is_plain_dir(entry)
                    if "\\" in entry.name and (is_dir or _is_link(entry)):
                        name = os.path.relpath(entry.path, place)
                        raise _backslash_name(place, name, instead)
                    if is_dir and deep and entry.path != library:
                        pending.append(entry.path)
        except (FileNotFoundError, NotADirectoryError):
            continue  # gone since it was listed
        except OSError as exc:
            # Not to be entered: then the SQL cannot pass through it either. Any other reason
            # (a path too long to list by its name) leaves a folder that was not looked at.
            # A folder above that cannot be listed is not the contract's author's, and neither is
            # one that macOS keeps from this process (the Trash, other apps' data).
            if exc.errno == errno.EPERM and sys.platform == "darwin":
                continue
            if deep and (exc.errno != errno.EACCES or os.access(directory, os.X_OK)):
                raise _unlisted_folder(place, directory, exc) from None
    return left


def _own_repository(instead: str) -> str:
    """The way on when the home folder is what is looked at, because of the folder ``instead``."""
    return (
        f"Run 'git init' in the project that {instead!r} belongs to, so that it is looked at and "
        "not the home folder."
        if instead
        else ""
    )


def _unlisted_folder(place: str, directory: str, exc: OSError) -> DuckDBSandboxError:
    _log.warning("duckdb_sandbox_folder_not_listed: folder=%s below=%s", directory, place)
    return _sandbox_error(
        what=f"The folder {directory!r} cannot be listed ({exc.strerror or 'an error'})",
        why="With DuckDB 2 a folder or link with a backslash in its name could lead contract SQL "
        "out of its folders, so forge looks for one first.",
        fix="Make the folder readable, or remove it, or install 'duckdb<2', which needs no such "
        "look.",
    )


def _backslash_name(place: str, name: str, instead: str = "") -> DuckDBSandboxError:
    _log.warning("duckdb_sandbox_name_refused: folder=%s name=%s", place, name)
    return _sandbox_error(
        what=f"{place!r} holds {name!r}, a folder or link with a backslash in its name",
        why="With DuckDB 2 such a name could lead contract SQL out of its folders.",
        fix="Rename or remove it, or install 'duckdb<2'."
        + (f" Or: {_own_repository(instead)}" if instead else ""),
    )


def _too_many_names(directory: str, limit: int, instead: str = "") -> DuckDBSandboxError:
    first = _own_repository(instead)
    return _sandbox_error(
        what=f"There are more than {limit} files and folders to look at before contract SQL runs "
        f"on DuckDB 2 (it stopped in {directory!r})",
        why="With DuckDB 2 a folder or link with a backslash in its name could lead contract SQL "
        "out of its folders, so forge looks for one first.",
        fix=(f"{first} Or, a" if first else "A")
        + f"s the operator, raise {LINK_WALK_MAX_ENTRIES_ENV} (now {limit}), or install "
        "'duckdb<2', which needs no such look.",
    )


def folders_may_have_changed() -> None:
    """Forget what :func:`_refuse_backslash_names` and :func:`_refuse_outward_links` found clean:
    a step of the run that makes folders or links from text (a build, a tool, an unpacked bundle)
    calls this when it ends, and the next contract SQL has its folders looked at again."""
    _CLEAN_GENERATION[0] += 1
    _CLEAN_CHECKS.clear()


def secure_duckdb_connect(
    database: PathLike = ":memory:",
    *,
    allow: DuckDBAllowlist,
    extensions: Iterable[str] = (),
    read_only: bool = False,
    config: Optional[Mapping[str, Any]] = None,
    before_lock: Optional[Callable[[Any], None]] = None,
    s3_listing: bool = False,
    contract_dir: Optional[PathLike] = None,
) -> "duckdb.DuckDBPyConnection":
    """Open DuckDB with file and network access confined to ``allow``.

    ``s3_listing`` is for the one connection that lists objects forge names itself
    (``providers/_s3_listing.py``) and runs no contract text: on DuckDB 1.5.x it leaves
    ``s3_url_compatibility_mode`` at DuckDB's default (off), so ``glob()`` expands ``*``. A
    connection that runs contract SQL never sets it.

    ``contract_dir`` is the folder of the contract that names ``database``, for a file that lies
    elsewhere: the views in it can use what the contract's repository holds
    (:func:`_refuse_backslash_names`).

    ``allow`` is required: each caller states what it legitimately reads and
    writes. A file-backed ``database`` needs no grant: it is opened before the
    lock, and its own WAL and checkpoint writes are not checked against the
    allowlist (``test_file_database_writes_and_checkpoints_under_the_lock``), so
    granting its directory would only widen what the SQL can read (for the
    local provider's ``persist`` mode, all of ``~/.fluid``). ``extensions`` are installed if missing and loaded before the lock; nothing
    can be loaded after it. ``before_lock(con)`` runs once the extensions are
    in, for set-up that needs access the SQL must not have, such as attaching a
    declared source database or creating an object-store secret. ``config``
    takes scalar start-up options (``threads``, ``TimeZone``), which cannot be
    changed once the configuration is locked. Spill files go to a 0700 directory
    this creates under ``$TMPDIR`` and removes once the connection is gone, not
    to DuckDB's relative default (:func:`_own_spill_dir`). On DuckDB 2.x a database file the
    connection creates is written in the storage format DuckDB 1.5 writes
    (:func:`~fluid_build.providers._duckdb_compat.storage_compat_config`), unless
    ``config`` names ``storage_compatibility_version`` itself.

    Raises :class:`DuckDBSandboxError` for an older DuckDB, a bad allowlist
    entry, a file ``database`` this process already has open (its one
    shared instance is locked, so this connection could not be confined to
    ``allow``), or, for a connection that grants local files, a DuckDB 2.0 release
    under ``FLUID_DUCKDB_PATH_CHECK=strict`` or a value of that setting it does not
    take (:func:`_check_path_release`); whatever ``duckdb.connect``, an extension or
    ``before_lock`` raises is raised as it is, with the connection closed.
    """
    import duckdb

    version = _require_supported(duckdb)
    _check_path_release(version, allow)
    _refuse_caller_spill_dir(config)
    # Before DuckDB is touched, and outside the open lock: one check per connection.
    _refuse_outward_links(allow)
    target = os.fspath(database)
    refuse_backslash(target)
    if target and not target.startswith(":memory:") and os.path.exists(target):
        _refuse_backslash_names(allow, target, contract_dir)
    # A database file this creates stays readable by the oldest supported
    # DuckDB (see _duckdb_compat); a caller's own setting wins.
    options = {**storage_compat_config(version), **dict(config or {})}
    # One instance per file per process, and the sandbox's settings live on the
    # instance: without this, two threads opening one file configure each
    # other's connection (see _open_lock).
    with _open_lock(target):
        try:
            con = duckdb.connect(target, read_only=read_only, config=options)
        except duckdb.Error as exc:
            if "same database file with a different configuration" in str(exc):
                raise _already_open(target) from exc
            raise
        # Appended with the spill directory's remover as soon as there is one,
        # so a failure can run it AFTER the connection is closed.
        spill_cleanup: List["weakref.finalize"] = []
        try:
            scanners = _confine_connection(
                con,
                duckdb,
                target=target,
                allow=allow,
                extensions=extensions,
                before_lock=before_lock,
                spill_cleanup=spill_cleanup,
                s3_listing=s3_listing,
            )
        except BaseException:
            con.close()
            # Only now that DuckDB has let go: it may still hold open spill
            # files, and a removal underneath it would fail on Windows.
            for drop in spill_cleanup:
                drop()
            raise
    # A connection type that cannot be weakly referenced is opened without the record.
    with contextlib.suppress(TypeError):
        _CONNECTION_ALLOWLISTS[con] = allow
        if scanners:
            _CONNECTION_SCANNERS[con] = scanners
    return con


def _turn_off_s3_url_parameters(con: Any, duckdb: Any, *, s3_listing: bool = False) -> None:
    """Make DuckDB read an S3 URL as a name, never as a name plus per-request settings.

    DuckDB 2.x has a setting that switches the ``?s3_endpoint=...`` form off; 1.5.x has none,
    and its ``s3_url_compatibility_mode`` reads ``?``, ``#``, ``*``, ``[..]`` and ``{a,b}`` as
    part of the key. Set before the lock, so no SQL can set it back, and globally, so a cursor of
    the connection reads the same; called only once httpfs is loaded.
    """
    if duckdb_version(duckdb) >= (2, 0, 0):
        con.execute("SET GLOBAL s3_enable_deprecated_url_parameters = false")
    elif not s3_listing:
        con.execute("SET GLOBAL s3_url_compatibility_mode = true")


#: The settings httpfs fills from the ``AWS_*`` variables when it loads. A query reads them back in
#: plain text (``current_setting``, ``duckdb_settings()``, a view stored in a database file), and a
#: read of ``gs://`` or ``r2://`` signs with the same three.
_ENVIRONMENT_CREDENTIAL_SETTINGS = ("s3_access_key_id", "s3_secret_access_key", "s3_session_token")


def _has_secret_of_type(con: Any, kind: str) -> bool:
    return bool(
        first_row(
            con.execute(
                "SELECT 1 FROM duckdb_secrets() WHERE type = " + quote_ansi_string_literal(kind)
            )
        )
    )


def _has_secret_for_scope(con: Any, scope: str) -> bool:
    return bool(
        first_row(
            con.execute(
                "SELECT 1 FROM duckdb_secrets() WHERE list_contains(scope, "
                + quote_ansi_string_literal(scope)
                + ")"
            )
        )
    )


#: The name the secrets made from the environment start with. It sorts after the names forge's own
#: secrets take (DuckDB 1.5.x lets the lower name win when two secrets of one type answer for a
#: scope), so a secret forge made for a bucket is the one a read finds first there. DuckDB 2.0 does
#: not break such a tie by name; it does fill the key settings from the environment, and no tie
#: arises there because an environment secret is only made for a scope with no secret of its own.
ENVIRONMENT_SECRET_PREFIX = "zz_fluid_environment_"  # pragma: allowlist secret

#: The settings DuckDB fills from the proxy variables, with a proxy address that can carry a
#: user name and password.
_PROXY_CREDENTIAL_SETTINGS = ("http_proxy_username", "http_proxy_password")


def _setting_text(con: Any, duckdb: Any, name: str) -> str:
    try:
        row = first_row(con.execute(f"SELECT current_setting('{name}')"))
    except duckdb.Error:
        return ""
    return str(row[0]) if row and row[0] else ""


def _hold_proxy_in_a_secret(con: Any, duckdb: Any, loaded: FrozenSet[str]) -> None:
    """Move the proxy DuckDB took from the environment out of the settings into an ``http`` secret.

    The address can hold a user name and a password, and a setting is readable where a secret is
    not. A proxied read keeps its proxy through the secret. A connection that made an ``http``
    secret of its own keeps that one, and the settings are emptied all the same.
    """
    from urllib.parse import unquote, urlsplit

    # ``azure_http_proxy`` only where azure is loaded: naming one of an extension's settings
    # otherwise makes DuckDB load it.
    names = ("http_proxy", *(("azure_http_proxy",) if "azure" in loaded else ()))
    address = next((v for v in (_setting_text(con, duckdb, n) for n in names) if v), "")
    user = _setting_text(con, duckdb, "http_proxy_username")
    password = _setting_text(con, duckdb, "http_proxy_password")
    if (address or user or password) and not _has_secret_of_type(con, "http"):
        try:
            parts = urlsplit(address if "//" in address else "//" + address)
            host = parts.hostname or ""
            if address and host:
                shown = f"{host}:{parts.port}" if parts.port else host
                if ":" in host:  # an IPv6 literal
                    shown = f"[{host}]:{parts.port}" if parts.port else f"[{host}]"
                fields = [f"HTTP_PROXY {quote_ansi_string_literal(shown)}"]
                if parts.username or user:
                    fields.append(
                        "HTTP_PROXY_USERNAME "
                        + quote_ansi_string_literal(unquote(parts.username or user))
                    )
                if parts.password or password:
                    fields.append(
                        "HTTP_PROXY_PASSWORD "
                        + quote_ansi_string_literal(unquote(parts.password or password))
                    )
                con.execute(
                    f"CREATE TEMPORARY SECRET {ENVIRONMENT_SECRET_PREFIX}http (TYPE http, "
                    f"{', '.join(fields)})"
                )
        except (duckdb.Error, ValueError):
            # A proxy that cannot be held is dropped, not left readable; the address is not logged.
            _log.warning(
                "duckdb_proxy_not_held: the proxy address in the environment could not be read, "
                "so reads on this connection go out without the settings' copy of it"
            )
    for name in (*names, *_PROXY_CREDENTIAL_SETTINGS):
        with contextlib.suppress(duckdb.Error):
            con.execute(f"SET GLOBAL {name} = ''")


def _clear_environment_credentials(
    con: Any, duckdb: Any, loaded: FrozenSet[str] = frozenset({"httpfs"})
) -> None:
    """Move the credentials httpfs read from the environment out of the settings.

    A query can read a setting back, a secret it cannot (``duckdb_secrets`` and ``which_secret``
    are refused, and the secrets are redacted). So a connection whose reads would have used these
    settings, because it made no secret of its own, gets them as a temporary secret (``s3``, and
    ``gcs`` for ``gs://``, and ``s3`` scoped to ``r2://``) and the settings are emptied; a
    connection with a secret of its own just has them emptied, and its read finds that secret
    first. The proxy settings are held the same way (:func:`_hold_proxy_in_a_secret`). Set before
    the lock, so no SQL can set them back, and globally, so a cursor reads the same. A setting
    this DuckDB does not have is left alone, and a secret that cannot be made leaves the settings
    empty.
    """
    values = {
        name: _setting_text(con, duckdb, name) if "httpfs" in loaded else ""
        for name in _ENVIRONMENT_CREDENTIAL_SETTINGS
    }
    key, secret, token = (values[name] for name in _ENVIRONMENT_CREDENTIAL_SETTINGS)
    if key and secret:
        parts = (
            f"KEY_ID {quote_ansi_string_literal(key)}, SECRET {quote_ansi_string_literal(secret)}"
        )
        more = f", SESSION_TOKEN {quote_ansi_string_literal(token)}" if token else ""
        # ``(type, scope the secret answers for, scope clause, extra fields)``: an environment secret
        # is made unless one of the connection's own answers for that scope without a bucket
        # (a secret scoped to one bucket leaves ``s3a://`` and the rest of the scheme without one).
        for kind, covers, scope, extra in (
            ("s3", "s3://", "", more),
            ("gcs", "gs://", "", ""),
            ("s3", "r2://", "r2://", more),
        ):
            if _has_secret_for_scope(con, covers):
                continue
            name = ENVIRONMENT_SECRET_PREFIX + (scope[:-3] if scope else kind)
            scoped = f", SCOPE {quote_ansi_string_literal(scope)}" if scope else ""
            with contextlib.suppress(duckdb.Error):
                con.execute(f"CREATE TEMPORARY SECRET {name} (TYPE {kind}, {parts}{extra}{scoped})")
    for name in _ENVIRONMENT_CREDENTIAL_SETTINGS if "httpfs" in loaded else ():
        with contextlib.suppress(duckdb.Error):
            con.execute(f"SET GLOBAL {name} = ''")
    _hold_proxy_in_a_secret(con, duckdb, loaded)


def _aws_extension_refused() -> DuckDBSandboxError:
    return _sandbox_error(
        what="the DuckDB aws extension is loaded on a connection that runs contract SQL",
        why=(
            "The extension adds a table function that fills the S3 key settings from the AWS "
            "chain, and a statement could then read them back. forge resolves S3 credentials "
            "itself and holds them in a secret (providers/_s3_credentials.py), which needs "
            "httpfs alone."
        ),
        fix="Load httpfs only, and make the credentials with create_s3_secret.",
    )


def _refuse_the_aws_extension(con: Any) -> None:
    """Refuse a connection that has the ``aws`` extension loaded once its set-up has run."""
    rows = con.execute(
        "SELECT 1 FROM duckdb_extensions() WHERE loaded AND extension_name = 'aws'"
    ).fetchall()
    if rows:
        raise _aws_extension_refused()


def _confine_connection(
    con: Any,
    duckdb: Any,
    *,
    target: str,
    allow: DuckDBAllowlist,
    extensions: Iterable[str],
    before_lock: Optional[Callable[[Any], None]],
    spill_cleanup: List["weakref.finalize"],
    s3_listing: bool = False,
) -> FrozenSet[str]:
    """Apply the sandbox to an open connection, in the order the module docstring gives, and
    return the database scanners loaded on it (:data:`_DATABASE_SCANNERS`), whether ``extensions``
    named them or ``before_lock`` loaded them.

    Called with that database file's :func:`_open_lock` held, so no other
    thread is configuring this instance while these settings land.
    ``spill_cleanup`` is appended with the spill directory's remover once it
    exists, so the caller runs it after closing the connection.
    """
    try:
        con.execute("SET allow_persistent_secrets = false")
    except duckdb.Error as exc:
        # The first statement on a fresh connection: locked already means
        # this joined another connection's locked instance of the file.
        if "configuration has been locked" in str(exc):
            raise _already_open(target) from exc
        raise
    con.execute("SET allow_community_extensions = false")
    for ext in extensions:
        name = validate_ident(str(ext))
        if name.lower() == "aws":
            raise _aws_extension_refused()
        try:
            con.execute(f"LOAD {name}")
        except duckdb.Error:
            con.execute(f"INSTALL {name}")
            con.execute(f"LOAD {name}")
    if before_lock is not None:
        before_lock(con)
    _refuse_the_aws_extension(con)
    in_use = frozenset(
        str(row[0])
        for row in con.execute(
            "SELECT extension_name FROM duckdb_extensions() WHERE loaded"
        ).fetchall()
    )
    scanners = in_use & frozenset(_DATABASE_SCANNERS)
    # Only with httpfs in: naming one of its settings otherwise makes DuckDB autoload (and, when
    # it is not installed, install) the extension on a connection that never reads a URL.
    loaded = in_use & frozenset({"httpfs", "azure"})
    if "httpfs" in loaded:
        _turn_off_s3_url_parameters(con, duckdb, s3_listing=s3_listing)
    _clear_environment_credentials(con, duckdb, loaded)
    con.execute("SET autoinstall_known_extensions = false")
    con.execute("SET autoload_known_extensions = false")
    # Before the allowlist, because DuckDB folds its temp directory into
    # allowed_directories: left at its relative default, that is a
    # directory the contract's repository owns (see _own_spill_dir).
    spill = _own_spill_dir()
    spill_cleanup.append(weakref.finalize(con, shutil.rmtree, spill, ignore_errors=True))
    con.execute(f"SET temp_directory = {quote_ansi_string_literal(spill)}")
    home = os.environ.get("HOME")
    if home:
        # duckdb/duckdb#26064: the allowlist check expands '~' with $HOME and
        # the open with this setting. Equal and locked, they cannot disagree.
        con.execute(f"SET home_directory = {quote_ansi_string_literal(home)}")
    _refuse_escaping_remote_prefixes(allow)
    directories = [_with_sep(d) for d in allow.dirs] + list(allow.remote_prefixes)
    con.execute(f"SET allowed_directories = {_sql_list(directories)}")
    # The CA bundle is appended here and NOT folded into ``allow``: the
    # allowlist stays what the call site declared, so the read-back below and
    # every caller that reads ``allow`` as a declared-inputs list are unchanged.
    # What is granted is a private copy, never the host store: a granted path
    # can be written (:func:`_private_ca_bundle`).
    own: List[str] = []
    host_bundle = _ca_bundle_for_remote(allow)
    if host_bundle is not None:
        private = _private_ca_bundle(host_bundle)
        directory = os.path.dirname(private)
        exposed = _ca_dir_within_a_grant(directory, allow)
        if exposed is not None:
            # Writable by the SQL whatever the mode, so worse than no grant.
            shutil.rmtree(directory, ignore_errors=True)
            _log.warning(
                "duckdb_ca_bundle_grant_skipped: the temporary directory would sit inside "
                "the granted directory %s, where contract SQL could replace the trust "
                "store this connection reads. A remote read may fail on DuckDB 2.0 with "
                "'Cannot read a CA certificate bundle'; point TMPDIR outside the granted "
                "tree to restore it.",
                exposed,
            )
        else:
            try:
                # GLOBAL, not the session default: ca_cert_file is a LOCAL-scope
                # setting, so a session-scoped pin leaves con.cursor() with ''
                # and its remote reads failing on 2.0.0 (measured). The lock
                # still refuses a change afterwards, GLOBAL or not.
                con.execute(f"SET GLOBAL ca_cert_file = {quote_ansi_string_literal(private)}")
            except duckdb.Error:
                # httpfs is not loaded, so the setting is not in the catalog and
                # DuckDB will never open this copy. Granting it would leave a
                # writable file in allowed_paths for a benefit that cannot
                # exist -- the azure extension takes exactly this path, and its
                # own TLS does not read the bundle from here.
                shutil.rmtree(directory, ignore_errors=True)
            else:
                spill_cleanup.append(
                    weakref.finalize(con, shutil.rmtree, directory, ignore_errors=True)
                )
                own.append(private)
    con.execute(f"SET allowed_paths = {_sql_list([*allow.paths, *own])}")
    con.execute("SET enable_external_access = false")
    con.execute("SET lock_configuration = true")
    _refuse_ungranted_dirs(con, allow, spill)
    _refuse_ungranted_paths(con, allow, own)
    return scanners


def _already_open(target: str) -> DuckDBSandboxError:
    return _sandbox_error(
        what=f"DuckDB database {target!r} is already open in this process",
        why=(
            "DuckDB shares one instance per database file within a process, and the "
            "sandbox locks that instance's configuration, so a second connection to an "
            "open file cannot be sandboxed with its own allowlist."
        ),
        fix=(
            "Close the other connection to this file first, or give this run its own "
            "database file."
        ),
    )


def is_unloaded_function(exc: BaseException) -> bool:
    """Whether ``exc`` is a function whose extension autoloading would have loaded.

    DuckDB's catalog error: ``Table Function with name "sqlite_scan" is not in
    the catalog, but it exists in the sqlite_scanner extension``.
    """
    text = str(exc)
    return "but it exists in the" in text and "extension" in text


def is_sandbox_refusal(exc: BaseException) -> bool:
    """Whether ``exc`` is DuckDB refusing a path or setting the sandbox denies.

    A path :func:`confine_sql_paths` refuses is one too: SQL that was refused is not run again.
    """
    if isinstance(exc, DuckDBSandboxError):
        return True
    try:
        import duckdb
    except ImportError:  # pragma: no cover - only reachable without duckdb
        return False
    if isinstance(exc, duckdb.PermissionException):
        return True
    # Under the lock no SQL can SET a setting back, nor pull in an extension
    # (autoloading is off): DuckDB's own advice to do either cannot be taken.
    # ``read_csv('https://...')`` says "requires the extension"; a function such
    # as ``sqlite_scan`` "is not in the catalog, but it exists in the
    # sqlite_scanner extension".
    text = str(exc)
    return isinstance(exc, duckdb.Error) and (
        "configuration has been locked" in text
        or "requires the extension" in text
        or is_unloaded_function(exc)
    )


def sandbox_refusal_message(
    allow: DuckDBAllowlist, refused: BaseException, error: Optional[BaseException] = None
) -> str:
    """``error`` (else ``refused``) as text, ending with :func:`sandbox_refusal_hint` when it has one."""
    text = user_error_text(error if error is not None else refused)
    hint = sandbox_refusal_hint(allow, refused)
    return f"{text} {hint}" if hint else text


def sandbox_refusal_hint(allow: DuckDBAllowlist, refusal: Optional[BaseException] = None) -> str:
    """One sentence naming what the refused SQL could have read instead.

    With the ``refusal`` itself, a function from an extension that was not
    loaded is named as such rather than as a path to declare.
    """
    if isinstance(refusal, DuckDBSandboxError) and refusal.fix:
        return ""  # a refusal of this module says what to do itself
    if refusal is not None and is_unloaded_function(refusal):
        return (
            "DuckDB refused it: contract SQL runs with extension autoloading off and "
            "cannot INSTALL or LOAD one, so functions from extensions the engine does not "
            "load (sqlite_scan, read_xlsx, ST_Read, delta_scan, iceberg_scan) are not "
            "available. Read the data as CSV, Parquet or JSON, or land it with an "
            "acquisition build first."
        )
    granted = [*allow.dirs, *allow.paths, *allow.remote_prefixes]
    where = ", ".join(granted) if granted else "nothing (in-memory only)"
    # Named because it is readable, not because anyone declared it: a remote read
    # also grants the host's trust store (:func:`_ca_bundle_for_remote`), so
    # "only the locations the contract declares" would be false here. Left out
    # when there is no remote prefix, where it would be noise on every refusal.
    # Named without its path: what SQL can read is the private copy
    # :func:`_private_ca_bundle` made for this connection, not the host store
    # this returns, and printing the store would point the reader at a file the
    # SQL was in fact refused. It can overstate by one line -- the grant is
    # dropped when the pin cannot land or the copy would be exposed -- which is
    # the safe direction for a sentence about what SQL may read.
    also = (
        ", and a private copy of the host's TLS trust store, which a remote read needs"
        if _ca_bundle_for_remote(allow)
        else ""
    )
    return (
        "DuckDB refused it: contract SQL may only read and write the locations the "
        f"contract declares and its own directory ({where}){also}. Declare the file as "
        "an input under the contract's directory or workspace, or move it there "
        f"(the operator can allow another directory with {OPERATOR_DIRS_ENV})."
    )


__all__ = [
    "BROAD_ROOT_REASONS",
    "CA_DIR_PREFIX",
    "LINK_CHECK_MEMO_SECONDS",
    "LINK_WALK_DEFAULT_MAX_ENTRIES",
    "LINK_WALK_MAX_ENTRIES_ENV",
    "MIN_DUCKDB_VERSION",
    "SUPPORTED_DUCKDB_SPEC",
    "UNSUPPORTED_FROM_DUCKDB_VERSION",
    "OPERATOR_DIRS_ENV",
    "SPILL_DIR_PREFIX",
    "DuckDBAllowlist",
    "DuckDBSandboxError",
    "WorkspaceGrant",
    "broad_root_reason",
    "confine_connection_sql",
    "confine_declared",
    "declared_output",
    "confine_sql_paths",
    "copy_tmp_path",
    "copy_tmp_paths",
    "declaration_roots",
    "duckdb_version",
    "is_remote_location",
    "is_sandbox_refusal",
    "is_unloaded_function",
    "operator_allowed_dirs",
    "refuse_broad_root",
    "sandbox_refusal_hint",
    "sandbox_refusal_message",
    "secure_duckdb_connect",
    "unaliased_dir",
    "workspace_grant",
]
