# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""fluid split — split a flat contract into composable fragments.

This is the inverse of ``fluid bundle``.  By default the major sections
(sovereignty, accessPolicy, builds, exposes) become separate YAML files under
``fragments/``, referenced via ``$ref`` pointers from the root contract;
``--parts`` chooses others (SQL, quality rules, columns, extension blocks,
description texts).

A YAML root keeps every comment and every other byte: only the moved parts
are cut out of its text. The result is checked before the command ends: the
split contract composes to the same document as the original, or nothing is
left changed, no file and no directory. No file is written over but the
contract split in place, or a byte-for-byte copy of it in ``--out`` that is
the only name of its file: not by a fragment, and not by the root. The same holds
for every environment with an overlay beside the contract that is written: one that
composed before the split composes to the same document after it.

Usage:
    fluid split contract.fluid.yaml
    fluid split contract.fluid.yaml --parts builds,exposes,sql
    fluid split contract.fluid.yaml --dry-run
    fluid split contract.fluid.yaml --out ./output
"""

from __future__ import annotations

import argparse
import functools
import json
import logging
import os
import stat
import sys
from pathlib import Path
from typing import (
    Any,
    Callable,
    Collection,
    Dict,
    Iterable,
    List,
    Mapping,
    Optional,
    Sequence,
    Tuple,
    Union,
)

from fluid_build._console import shown_error

COMMAND = "split"


def register(subparsers: argparse._SubParsersAction) -> None:
    from fluid_build.cli.forge_contract_fragments import DEFAULT_PARTS, PARTS

    p = subparsers.add_parser(
        COMMAND,
        help="Split a flat contract into composable fragments with $ref pointers",
        description=(
            "Split a monolithic FLUID contract into a fragment-first layout.\n"
            "Major sections (sovereignty, accessPolicy, builds, exposes) become\n"
            "separate files under fragments/, referenced via $ref; --parts\n"
            "chooses others. A YAML root keeps every comment.\n\n"
            "This is the inverse of 'fluid bundle'."
        ),
        epilog=(
            "Parts:\n"
            "  sovereignty, accessPolicy: each section to fragments/<name>.yaml\n"
            "  builds, exposes: each entry to fragments/<section>/<id>.yaml\n"
            "  sql: a build's properties.sql to sql/<build id>.sql\n"
            "  quality: an expose's contract.quality to fragments/quality/<exposeId>.yaml\n"
            "  schema: an expose's contract.schema to fragments/schemas/<exposeId>.yaml\n"
            "  extensions: each extension block to fragments/extensions/<name>.yaml\n"
            "  extensions.<name>: that one extension block\n"
            "  description: the description texts to docs/<part>.md\n\n"
            "A part that is already a $ref is left as it is, so splitting twice\n"
            "changes nothing. A file that exists is never written over, but for a\n"
            "byte-for-byte copy of the contract in --out that is the only name of\n"
            "its file. A relative $ref in a part that moves is rewritten to name\n"
            "the same file from the part's new one. With --out, the files relative\n"
            "$refs name must be under the output directory too, where they are\n"
            "beside the contract.\n\n"
            "An environment with an overlay beside the contract that is written, if it\n"
            "composed before, composes to the same document after, or the split is\n"
            "taken back. --dry-run writes nothing, so it does not check that.\n\n"
            "Examples:\n"
            "  fluid split contract.fluid.yaml                       # split in place\n"
            "  fluid split contract.fluid.yaml --parts builds,sql    # choose the parts\n"
            "  fluid split contract.fluid.yaml --dry-run             # preview changes\n"
            "  fluid split contract.fluid.yaml --out ./out           # different target\n"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p.add_argument("contract", help="Path to the flat FLUID contract file")
    p.add_argument(
        "--out",
        "-o",
        default=None,
        help="Output directory (default: same directory as the contract)",
    )
    p.add_argument(
        "--parts",
        default=",".join(DEFAULT_PARTS),
        help=(
            f"Comma-separated parts to move to files of their own (default: "
            f"{','.join(DEFAULT_PARTS)}); any of: {', '.join(PARTS)}, extensions.<name>"
        ),
    )
    p.add_argument(
        "--dry-run",
        action="store_true",
        help="Show what would be created without writing any files",
    )
    p.set_defaults(cmd=COMMAND, func=run)


def _load_contract(path: str) -> Dict[str, Any]:
    """Load a YAML or JSON contract file, with the loader's size and alias guard."""
    from fluid_build.loader import _parse_file

    contract_path = Path(path)
    if not contract_path.exists():
        raise FileNotFoundError(f"Contract file not found: {path}")
    contract = _parse_file(contract_path)
    if not isinstance(contract, dict):
        raise ValueError(f"contract root must be an object/dict: {path}")
    return contract


def run(args: argparse.Namespace, logger: logging.Logger) -> int:
    from fluid_build.cli.forge_contract_fragments import fragment_sites, parse_parts

    # ``..`` is taken as written, as forge's own files take it (``util/own_files``), so the
    # check, every file split reads and writes, and its take-back name the same place.
    contract_path = Path(os.path.normpath(args.contract))
    dry_run = args.dry_run
    out_dir = Path(os.path.normpath(args.out)) if args.out else contract_path.parent

    try:
        parts = parse_parts(getattr(args, "parts", None) or "")
    except ValueError as e:
        sys.stderr.write(f"❌ {shown_error(e)}\n")
        return 1
    try:
        contract = _load_contract(str(contract_path))
    except FileNotFoundError as e:
        sys.stderr.write(f"❌ {shown_error(e)}\n")
        return 2
    except Exception as e:
        sys.stderr.write(f"❌ Failed to load contract: {shown_error(e)}\n")
        return 1

    # A file that exists is never written over: a part bound for one gets the
    # next free name.
    taken: set = set()
    try:
        while True:
            sites = fragment_sites(contract, parts, taken)
            clash = {s.target for s in sites if _is_there(out_dir / s.target)} - taken
            if not clash:
                break
            taken |= clash
    except OSError as e:
        sys.stderr.write(f"❌ Split not written: {shown_error(e)}\n")
        return 1

    if not sites:
        sys.stderr.write(
            "ℹ Nothing to split — contract has no sections that benefit from fragments.\n"
        )
        return 0

    before, problem = _composed(contract_path)
    root_out = out_dir / contract_path.name
    in_envs: Dict[str, Dict[str, Any]] = {}
    broken: Dict[str, str] = {}
    # What the real run would refuse before writing, the dry run refuses too.
    try:
        problem = (
            problem
            or _unsafe_target(out_dir, root_out, [site.target for site in sites])
            or _root_in_the_way(contract_path, root_out, before)
        )
        if not problem:
            in_envs, broken = _composed_in_envs(root_out)
    except OSError as e:
        problem = str(e)
    if problem:
        sys.stderr.write(f"❌ Split not written: {shown_error(problem)}\n")
        return 1

    for env, why in broken.items():
        sys.stderr.write(
            f"ℹ Not checked for env {env}: the contract does not compose with its overlay as "
            f"it is: {shown_error(why)}\n"
        )
    if dry_run:
        _print_dry_run(contract, parts, taken)
        return 0

    root_text, fragments, lost_comments = _split(contract_path, contract, sites, parts, taken)
    problem = _write_checked(before, root_out, root_text, fragments, out_dir, in_envs)
    if problem:
        sys.stderr.write(f"❌ Split not written: {shown_error(problem)}\n")
        return 1

    # Tell the user what happened.
    sys.stderr.write(f"✅ Split into {len(fragments)} fragments:\n")
    for rel_path in sorted(fragments):
        sys.stderr.write(f"   {rel_path}\n")
    sys.stderr.write(f"\n   Root contract updated with $ref pointers: {root_out}\n")
    if lost_comments is not None:
        sys.stderr.write(f"   ℹ Comments in the root were not kept: {lost_comments}.\n")
    sys.stderr.write("   Run fluid bundle to see the resolved output.\n")

    logger.info(
        "split_complete",
        extra={"fragments": len(fragments), "out_dir": str(out_dir)},
    )
    return 0


def _composed(contract_path: Path) -> Tuple[Dict[str, Any], Optional[str]]:
    """``(document, None)``: what the contract composes to here, the document its
    split is checked against; or ``({}, why)`` when it does not compose here (a
    ref that needs FLUID_REF_ROOT, say), so it cannot be split, dry run included."""
    from fluid_build.loader import compose_contract

    try:
        return compose_contract(contract_path).document, None
    except Exception as exc:  # noqa: BLE001 - reported; nothing is written
        return {}, f"the contract does not compose here, so its split could not be checked: {exc}"


def _composed_in_envs(root: Path) -> Tuple[Dict[str, Dict[str, Any]], Dict[str, str]]:
    """``(documents, broken)``: what the contract at ``root``, where the split writes,
    composes to for each environment with an overlay beside it; and why, for each that
    does not compose already, which a split can neither break nor be checked against.
    No contract is at ``root`` yet when it is split into another directory, and then no
    environment there is one that works."""
    from fluid_build.loader import available_overlay_envs, compose_contract

    documents: Dict[str, Dict[str, Any]] = {}
    broken: Dict[str, str] = {}
    if not root.exists():
        return documents, broken
    named = available_overlay_envs(root)
    for env in (*named, *_files_that_name(root, named)):
        try:
            documents[env] = compose_contract(root, env).document
        except Exception as exc:  # noqa: BLE001 - named; the split goes on
            if env in named:
                broken[env] = str(exc)
    return documents, broken


def _files_that_name(root: Path, named: Collection[str]) -> List[str]:
    """The environments, not in ``named``, whose overlay may be a file beside ``root`` that names
    it: ``--env dev`` reads a ``dev.yaml`` too. Most files there are no overlay, and one that does
    not name the root cannot refer to a part that moves, so only those that do are looked at."""
    from fluid_build.loader import _OVERLAY_SUFFIXES

    found: List[str] = []
    for file in sorted(root.parent.iterdir()):
        if file.name == root.name or file.suffix.lower() not in _OVERLAY_SUFFIXES:
            continue
        env = file.stem
        if env.startswith(f"{root.stem}."):
            env = env[len(root.stem) + 1 :]
        if env in named or env in found or not file.is_file():
            continue
        try:
            names_it = root.name.encode("utf-8") in file.read_bytes()
        except OSError:
            continue  # --env could not read it either
        if names_it:
            found.append(env)
    return found


def _is_there(path: Path) -> bool:
    """``path.exists()``, but raising the ``OSError`` of one that cannot be looked at, on
    every Python: some call it missing, and it would be written over or fail halfway."""
    try:
        path.stat()
    except (FileNotFoundError, NotADirectoryError):
        return False
    return True


def _no_directory(out_dir: Path, rel_paths: Iterable[str]) -> Optional[str]:
    """Which file is where the split needs a directory, the output directory or one below
    or above it, if one is: no file can be written under it."""
    for folder in dict.fromkeys((out_dir, *((out_dir / rel).parent for rel in rel_paths))):
        for path in (folder, *folder.parents):
            try:
                mode = path.stat().st_mode
            except (FileNotFoundError, NotADirectoryError):
                continue
            if not stat.S_ISDIR(mode):
                return f"{path} is not a directory"
            break
    return None


def _print_dry_run(contract: Dict[str, Any], parts: Sequence[str], taken: Collection[str]) -> None:
    from fluid_build.cli.forge_contract_fragments import describe_fragment_layout

    targets = describe_fragment_layout(contract, parts, taken)
    sys.stderr.write(f"Would create {len(targets)} fragments:\n")
    for target in targets:
        sys.stderr.write(f"   {target}\n")


def _unsafe_target(out_dir: Path, root_out: Path, rel_paths: Collection[str]) -> Optional[str]:
    """Why the split cannot be written where it goes, if it cannot: a symlink at
    the root's name, a directory on the way to the output directory, below the
    folder split runs in, that is a symlink leading outside it (the rule of
    ``util/own_files``, which writes the root), or a symlinked directory on the
    way to a fragment, where a file written would land outside the output
    directory; or a file where a directory has to be. Checked before the dry run lists anything, and again before the
    first write."""
    from fluid_build.util.own_files import OwnFileRefused, check_folder

    if root_out.is_symlink():
        # open(..., "w") would write through it, a dangling one included, and the
        # undo could only remove the link, leaving the written file where it points.
        return f"{root_out} is a symlink; split writes no file through one"
    try:
        check_folder(root_out)
    except OwnFileRefused as refused:
        return str(refused)
    for rel_path in rel_paths:
        link = _symlink_on_the_way(out_dir, rel_path)
        if link is not None:
            return f"{link} is a symlink; split writes no file through one"
    return _no_directory(out_dir, rel_paths)


def _root_in_the_way(contract_path: Path, root_out: Path, before: Dict[str, Any]) -> Optional[str]:
    """Why the root cannot be written to ``root_out``, a file already there, if it
    cannot. Split writes over no file but the contract it splits in place; a
    byte-for-byte copy of it that is the only name of its file may be written
    over too, as nothing is lost. Any other file is refused, a split of this
    contract written there before included: a second split beside it would
    only add '-2' copies and leave the first one's fragments unreferenced."""
    from fluid_build.loader import compose_contract

    if not root_out.exists():
        return None
    try:
        if root_out.samefile(contract_path):
            # The contract itself, unless it is another link to it elsewhere.
            if root_out.parent.samefile(contract_path.parent):
                return None
        elif root_out.is_file():
            info = root_out.stat()
            # The root is written in place: a copy that is also another name
            # of a third file (a hard link) would change that file too.
            if (
                info.st_nlink == 1
                and info.st_size == contract_path.stat().st_size
                and root_out.read_bytes() == contract_path.read_bytes()
            ):
                return None
    except OSError:
        pass  # what cannot be compared is another file
    try:
        same = compose_contract(root_out).document == before
    except Exception:  # noqa: BLE001 - one that does not compose is another contract
        same = False
    try:
        linked = root_out.stat().st_nlink > 1
    except OSError:
        linked = True  # not known to be the only name of its file
    if same and not linked:
        return (
            f"{root_out} already holds this contract (it composes to the same document); "
            f"split writes over no file. To split that one, run: fluid split {root_out}"
        )
    if same:
        # Split in place, it would be written through the link: the other name,
        # the contract in its own directory say, would change with it.
        return (
            f"{root_out} already holds this contract, but is also another name of a "
            f"file (a hard link) that splitting it would change too; split writes over "
            f"no file. Move it away, or choose another --out"
        )
    return (
        f"{root_out} already exists; split writes over no file but the contract it "
        f"splits in place. Move it away, or choose another --out"
    )


def _symlink_on_the_way(out_dir: Path, rel_path: str) -> Optional[Path]:
    """The first directory between ``out_dir`` and ``rel_path`` that is a symlink, if
    any: a fragment written through it would land outside the output directory."""
    current = out_dir
    for part in Path(rel_path).parts[:-1]:
        current = current / part
        if current.is_symlink():
            return current
    return None


def _split(
    contract_path: Path,
    contract: Dict[str, Any],
    sites: Sequence[Any],
    parts: Sequence[str],
    taken: Collection[str],
) -> Tuple[str, Dict[str, str], Optional[str]]:
    """``(root_text, fragments, why_comments_were_not_kept)``.

    A YAML root is spliced (every byte outside the moved parts kept); a JSON
    root, or YAML that cannot be spliced safely, is split as parsed data,
    into the same files.
    """
    from fluid_build.cli._split_text import SpliceRefused, split_yaml_text
    from fluid_build.cli.forge_contract_fragments import split_contract_to_fragments

    is_json = contract_path.suffix.lower() == ".json"
    why: Optional[str] = None
    if not is_json:
        # Read and written untranslated, so a CRLF file keeps its line ends.
        with open(contract_path, encoding="utf-8", newline="") as handle:
            text = handle.read()
        try:
            root_text, fragments = split_yaml_text(text, sites, contract)
            return root_text, fragments, None
        except SpliceRefused as exc:
            why = str(exc)
        # Under a suffix that is not JSON's, the loader reads JSON too, tabs included.
        is_json = _is_json(contract_path, text)
    root, fragments = split_contract_to_fragments(contract, parts, taken=taken)
    if is_json:
        return json.dumps(root, indent=2, ensure_ascii=False) + "\n", fragments, None
    import yaml

    from fluid_build.cli.forge_contract_fragments import _exact_dumper

    dumped = yaml.dump(
        root, Dumper=_exact_dumper(), default_flow_style=False, sort_keys=False, allow_unicode=True
    )
    return dumped, fragments, why


def _is_json(contract_path: Path, text: str) -> bool:
    """Whether the loader reads ``text`` as JSON, though its file is not named ``.json``."""
    if contract_path.suffix.lower() in (".yaml", ".yml"):
        return False
    try:
        json.loads(text)
    except ValueError:
        return False
    return True


def _write_checked(
    before: Dict[str, Any],
    root_out: Path,
    root_text: str,
    fragments: Dict[str, str],
    out_dir: Path,
    in_envs: Optional[Mapping[str, Dict[str, Any]]] = None,
) -> Optional[str]:
    """Write the split layout, then check it composes to ``before``, what the
    original composed to, and for each environment of ``in_envs`` to its document there.

    Fragments first and the root last, so the contract stays whole until the
    root changes. When a write fails, or the split contract does not compose
    to the same document (a part that could not be moved exactly), all of it
    is taken back: every file written, the root's old text, and every
    directory made for them, ``--out`` included, so the tree is as it was.
    The reason is returned. An interrupt halfway (Ctrl-C, an exit) is taken
    back too, and raised again.
    """
    from fluid_build.loader import compose_contract
    from fluid_build.util.own_files import write_bytes

    unsafe = _unsafe_target(out_dir, root_out, fragments)
    if unsafe:
        return unsafe
    encoded = _encoded(root_out, root_text, fragments, out_dir)
    if isinstance(encoded, str):
        return encoded
    data, root_data = encoded
    original_root: Optional[bytes] = root_out.read_bytes() if root_out.exists() else None
    made: List[Path] = []
    written: List[Path] = []
    root_reached = False
    try:
        for target, encoded in data.items():
            _make_dirs(target.parent, made)
            with open(target, "xb") as handle:
                # Taken back from here on, whatever happens to the write.
                written.append(target)
                handle.write(encoded)
        _make_dirs(root_out.parent, made)
        # Before the write, not after it: the root is truncated before it is
        # written, so an interrupt that comes just then finds it empty. It is
        # written in place, never through a link put at its name meanwhile.
        root_reached = True
        write_bytes(root_out, root_data)
        if compose_contract(root_out).document != before:
            raise ValueError("the split contract does not compose to the original one")
        for env, document in (in_envs or {}).items():
            _check_env(root_out, env, document)
    except Exception as exc:  # every failure is taken back
        return _taken_back(exc, written, root_out if root_reached else None, original_root, made)
    except (KeyboardInterrupt, SystemExit) as exc:  # an interrupt too, then raised again
        return _taken_back(exc, written, root_out if root_reached else None, original_root, made)
    return None


def _check_env(root: Path, env: str, before: Dict[str, Any]) -> None:
    """Raise ``ValueError`` when the split contract does not compose to ``before`` for ``env``:
    its overlay names a value inside a part that moved, by a ``$ref`` to the root say."""
    from fluid_build.loader import compose_contract

    try:
        why = "" if compose_contract(root, env).document == before else "it composes to another one"
    except Exception as exc:  # noqa: BLE001 - said, and the split is taken back
        why = str(exc)
    if why:
        raise ValueError(
            f"for env {env} the split contract does not compose to the original one ({why}). "
            "Keep the part its overlay refers to in the root: name the other parts with --parts"
        )


def _encoded(
    root_out: Path, root_text: str, fragments: Dict[str, str], out_dir: Path
) -> Union[str, Tuple[Dict[Path, bytes], bytes]]:
    """Every text of the split as bytes, each fragment's by its path, and the
    root's; or why one cannot be written.

    Encoded before a file or a directory is made: one with no UTF-8 form (a lone
    surrogate in a part, or in a key a JSON root keeps: JSON can escape one) is
    refused with nothing to take back. The bytes are written as they are, so a
    \\r in a text stays a \\r.
    """
    data: Dict[Path, bytes] = {}
    for rel_path, content in fragments.items():
        try:
            data[out_dir / rel_path] = content.encode("utf-8")
        except UnicodeEncodeError as exc:
            return f"{rel_path} cannot be written as UTF-8: {exc}"
        except Exception as exc:  # noqa: BLE001 - a part that is no text: refused, nothing made
            return f"{rel_path} cannot be written: {exc}"
    try:
        return data, root_text.encode("utf-8")
    except UnicodeEncodeError as exc:
        return f"{root_out} cannot be written as UTF-8: {exc}"


def _taken_back(
    exc: BaseException,
    written: List[Path],
    root_out: Optional[Path],
    original_root: Optional[bytes],
    made: List[Path],
) -> str:
    """Take back a split that ``exc`` stopped halfway, and say why it stopped.

    Ctrl-C or an exit, halfway or during the take-back: the unchecked split is
    taken back all the same, and the first interrupt is raised again.
    """
    left, interrupted = _take_back(written, root_out, original_root, made)
    interrupt = interrupted if isinstance(exc, Exception) else exc
    if interrupt is not None:
        if left:
            sys.stderr.write(f"❌ Split interrupted; could not take back {'; '.join(left)}\n")
        raise interrupt
    if left:
        return f"{exc}; and split could not take back {'; '.join(left)}"
    return f"{exc}; nothing was changed"


def _take_back(
    written: List[Path], root_out: Optional[Path], original_root: Optional[bytes], made: List[Path]
) -> Tuple[List[str], Optional[BaseException]]:
    """Undo a split that failed halfway.

    The root first (``root_out``, ``None`` when the write never reached it):
    written back when its bytes differ from ``original_root``, so a read-only
    one that could not be opened is left alone; removed when it was not there
    before. Then the files ``written``, then the directories ``made``, deepest
    first. The root goes first, so an undo cut short leaves the contract as it
    was, not a split root whose fragments are gone.

    Every step is tried whatever an earlier one did, an interrupt (a second
    Ctrl-C) included, and none raises. Returns what could not be undone, one
    entry per path, and the first interrupt, for the caller to raise again.
    """
    steps: List[Tuple[Path, Callable[[], Any]]] = []
    if root_out is not None:
        steps.append((root_out, functools.partial(_put_back, root_out, original_root)))
    steps += [(path, functools.partial(path.unlink, missing_ok=True)) for path in written]
    steps += [(directory, directory.rmdir) for directory in reversed(made)]
    left: List[str] = []
    interrupt: Optional[BaseException] = None
    for path, step in steps:
        try:
            step()
        except Exception as exc:  # reported; the next step still runs
            left.append(f"{path}: {_why(exc)}")
        except (KeyboardInterrupt, SystemExit) as exc:  # the same, and raised again after
            left.append(f"{path}: {_why(exc)}")
            if interrupt is None:
                interrupt = exc
    return left, interrupt


def _why(exc: BaseException) -> str:
    """What stopped a take-back step: the OS's reason, the message, or the name."""
    return getattr(exc, "strerror", None) or str(exc) or type(exc).__name__


def _put_back(root: Path, original: Optional[bytes]) -> None:
    """``root`` as it was before the split: ``original`` written back when its
    bytes differ from it, or removed when there was none. A link put at its
    name is replaced, not written through."""
    from fluid_build.util.own_files import write_bytes

    if original is None:
        root.unlink(missing_ok=True)
    elif root.is_symlink() or not root.is_file() or root.read_bytes() != original:
        write_bytes(root, original)


def _make_dirs(directory: Path, made: List[Path]) -> None:
    """``directory`` and each missing directory above it, every one it creates
    added to ``made`` (``mkdir(parents=True)`` says nothing of which it made)."""
    missing: List[Path] = []
    while directory != directory.parent and not directory.exists():
        missing.append(directory)
        directory = directory.parent
    for path in reversed(missing):
        path.mkdir()
        made.append(path)
