# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``str()`` of a typed error spells the control characters of contract text, never sends them.

``render``, ``detail`` and ``_render_plain`` already spell each character that is not
printable. ``str(error)``, an f-string, a ``%s`` log line and a Python traceback went around
them: ``Exception.__str__`` returned the raw ``what``. Every one of those now returns the
spelled text, for every typed error class the package defines. Text without a control
character (or with line breaks only) is returned byte for byte, and the dataclass fields,
``args[0]``, ``as_json`` and ``extras`` stay the raw data they are.
"""

from __future__ import annotations

import ast
import dataclasses
import importlib
import json
import logging
import traceback
import warnings
from pathlib import Path
from typing import Dict, Iterable, List, Set, Type

import pytest

import fluid_build
from fluid_build._errors import FluidUserError
from fluid_build.secrets.errors import SecretError

pytestmark = pytest.mark.unit

#: An OSC title, a bell, a screen clear, a bidi override, a line separator, a C1 CSI, DEL and a
#: carriage return: each moves the terminal or the text when sent as written.
HOSTILE = "orders\x1b]0;owned\x07\x1b[2J\u202e\u2028\x9b31m\x7f\r"
SPELLED = "orders\\x1b]0;owned\\x07\\x1b[2J\\u202e\\u2028\\x9b31m\\x7f\\r"

_PACKAGE_ROOT = Path(fluid_build.__file__).parent


def _sent_controls(text: str) -> set:
    """The characters of ``text`` a terminal acts on: every one that is not printable, but the
    line breaks a message may hold."""
    return {c for c in text if c not in "\n" and not c.isprintable()}


# ── every typed error class, found two ways ────────────────────────────────


def _subclasses(base: type) -> Set[type]:
    found: Set[type] = set()
    for sub in base.__subclasses__():
        found.add(sub)
        found |= _subclasses(sub)
    return found


def _typed_error_modules() -> Dict[str, str]:
    """Each class any module declares that derives, however far, from ``FluidUserError``, by
    name, with the module that declares it.

    Read from the source, so a subclass is counted whether or not anything imported its
    module: the import-based list below cannot hide one, and only the modules that declare a
    typed error need importing, not the whole package.
    """
    declared: Dict[str, Set[str]] = {}
    home: Dict[str, str] = {}
    for path in _PACKAGE_ROOT.rglob("*.py"):
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"))
        except (OSError, SyntaxError, UnicodeDecodeError):
            continue
        module = ".".join(("fluid_build", *path.relative_to(_PACKAGE_ROOT).with_suffix("").parts))
        module = module.removesuffix(".__init__")
        for node in ast.walk(tree):
            if isinstance(node, ast.ClassDef):
                names = set()
                for base in node.bases:
                    if isinstance(base, ast.Name):
                        names.add(base.id)
                    elif isinstance(base, ast.Attribute):
                        names.add(base.attr)
                declared.setdefault(node.name, set()).update(names)
                home.setdefault(node.name, module)
    typed = {"FluidUserError"}
    grew = True
    while grew:
        grew = False
        for name, parents in declared.items():
            if name not in typed and parents & typed:
                typed.add(name)
                grew = True
    return {name: home[name] for name in typed - {"FluidUserError"}}


def _import_declaring_modules(modules: Iterable[str]) -> List[str]:
    failed: List[str] = []
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        for name in sorted(set(modules)):
            try:
                importlib.import_module(name)
            except Exception:  # noqa: BLE001 - an optional dependency that is not installed
                failed.append(name)
    return failed


_DECLARED = _typed_error_modules()
_UNIMPORTABLE = _import_declaring_modules(_DECLARED.values())
_CLASSES: List[Type[FluidUserError]] = sorted(
    _subclasses(FluidUserError), key=lambda c: (c.__module__, c.__qualname__)
)
_IDS = [f"{c.__module__.removeprefix('fluid_build.')}.{c.__qualname__}" for c in _CLASSES]


def _hostile(cls: Type[FluidUserError]) -> FluidUserError:
    """``cls`` built with control characters in every field it takes."""
    kwargs = {
        f.name: HOSTILE
        for f in dataclasses.fields(cls)
        if f.init
        and f.type in ("str", str, "Optional[str]")
        and (
            f.default is dataclasses.MISSING
            and f.default_factory is dataclasses.MISSING  # type: ignore[misc]
            or f.name == "where"
        )
    }
    return cls(**kwargs)


def test_the_two_lists_of_typed_errors_agree():
    by_import = {c.__name__ for c in _CLASSES}
    by_syntax = set(_DECLARED)
    assert by_syntax <= by_import, (
        f"typed errors that are declared but were not imported: {sorted(by_syntax - by_import)}; "
        f"modules that would not import: {_UNIMPORTABLE}"
    )
    assert len(_CLASSES) >= 40, "the discovery found far fewer classes than the package declares"


# ── str, f-string, %s and traceback, for every class ───────────────────────


@pytest.mark.parametrize("cls", _CLASSES, ids=_IDS)
def test_str_of_every_typed_error_spells_the_controls_of_its_fields(cls):
    err = _hostile(cls)
    assert _sent_controls(str(err)) == set(), repr(str(err))
    assert SPELLED in str(err), "the text stays readable: spelled, not dropped"


@pytest.mark.parametrize("cls", _CLASSES, ids=_IDS)
def test_fstring_percent_s_and_a_traceback_of_every_typed_error_send_no_control(cls, caplog):
    err = _hostile(cls)
    assert _sent_controls(f"{err}") == set()
    assert _sent_controls("%s" % (err,)) == set()  # noqa: UP031
    assert _sent_controls(f"{err!s:>5}") == set()
    try:
        raise err
    except FluidUserError as raised:
        rendered = "".join(traceback.format_exception(raised))
    assert _sent_controls(rendered) == set()
    with caplog.at_level(logging.WARNING):
        logging.getLogger("test_typed_error_text").warning("refused: %s", err)
    assert _sent_controls(caplog.records[-1].getMessage()) == set()


@pytest.mark.parametrize("cls", _CLASSES, ids=_IDS)
def test_the_fields_and_the_json_stay_raw_data(cls):
    err = _hostile(cls)
    assert err.what == HOSTILE and err.why == HOSTILE and err.fix == HOSTILE
    assert err.args[0] == HOSTILE, "a caller that compares the message compares the data"
    assert json.loads(err.as_json())["what"] == HOSTILE
    assert _sent_controls(err.as_json()) == set(), "json.dumps escapes the controls itself"


@pytest.mark.parametrize("cls", [c for c in _CLASSES if issubclass(c, SecretError)])
def test_a_secret_error_spells_its_why_and_its_fix_as_well(cls):
    out = str(_hostile(cls))
    assert out.count(SPELLED) == 3, out
    assert _sent_controls(out) == set()


# ── plain text is returned as written ──────────────────────────────────────


def test_a_plain_what_is_returned_byte_for_byte():
    err = FluidUserError(what="placement refused: eu-west-1 only ✓", why="w", fix="f", doc="d")
    assert str(err) == "placement refused: eu-west-1 only ✓"
    assert str(err) is not None and f"{err}" == str(err)


@pytest.mark.parametrize("what", ["one\ntwo", "one\r\ntwo", "a\n\nb\n"])
def test_a_line_break_alone_is_not_spelled(what):
    assert str(FluidUserError(what=what, why="w", fix="f", doc="d")) == what


def test_a_secret_error_with_plain_text_keeps_its_three_part_form():
    err = SecretError(what="Reference refused", why="No store.", fix="Set one.", doc="d")
    assert str(err) == "Reference refused. No store. Fix: Set one."


def test_a_lone_carriage_return_is_spelled_and_a_crlf_beside_it_is_one_line_break():
    err = FluidUserError(what="one\r\ntwo\rthree", why="w", fix="f", doc="d")
    assert str(err) == "one\ntwo\\rthree"


# ── redacted before it is spelled ──────────────────────────────────────────


def test_a_secret_after_a_control_character_is_masked_in_str():
    from fluid_build.observability.secret_redactor import redact_secret_text

    err = FluidUserError(
        what="connect failed:\x1bpassword=hunter2 for the warehouse", why="w", fix="f", doc="d"
    )
    assert "hunter2" not in redact_secret_text(str(err))
