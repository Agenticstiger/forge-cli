# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Centralised console output for the FLUID CLI (tier-0 shared leaf).

All user-facing output should go through this module rather than bare
``print()`` calls.  When *rich* is installed the helpers produce coloured,
styled output; otherwise they fall back to plain text so the CLI remains
usable in minimal environments.

Diagnostic / debug messages should still use :mod:`logging`.

This module is a **tier-0 shared leaf** — stdlib-only (``rich`` is imported
optionally at module load, degrading gracefully when absent), with no
``fluid_build.*`` upstreams. It sits at the bottom of the import graph so both
``cli`` and ``build_runners`` can emit through the same renderer without the
``build_runners → cli`` edge that the ``[tool.importlinter]`` contracts forbid.
The public home used to be ``fluid_build.cli.console``; that module is now a
backwards-compat re-export shim so the ~50 existing ``from ...cli.console``
imports stay stable.
"""

from __future__ import annotations

import re
import sys
from typing import Any

try:
    from rich.console import Console as RichConsole
    from rich.text import Text as RichText

    RICH_AVAILABLE = True
except ImportError:  # pragma: no cover
    RICH_AVAILABLE = False

# ---------------------------------------------------------------------------
# Shared console instance – importable by every module.
# stderr=False ⇒ output goes to stdout (same as print()).
# ---------------------------------------------------------------------------
if RICH_AVAILABLE:
    console = RichConsole()
else:
    console = None  # type: ignore[assignment]


_RICH_TAG_PATTERN = re.compile(r"\[/?[a-z_ ]+\]")
_SECRET_OUTPUT_PATTERN = re.compile(
    r"(?i)\b(password|passphrase|token|secret|api[_ -]?key)\b(\s*[:=]\s*)([^\s,;]+)"
)
# The control characters (Unicode Cc) a terminal acts on: ESC opens an escape
# sequence, and the C1 range holds the one-byte CSI and OSC. Printed raw, a contract
# value or an exception message could clear the screen, retitle the window or show a
# link that opens another URL, and a carriage return lets the rest of a line print
# over its start. Tab and line feed stay; a CRLF line break reads as a line feed.
_CONTROL_CHARS = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]")


def _show_controls(text: str) -> str:
    """``text`` with each control character spelled ``\\xNN`` instead of sent to the terminal.

    Redact before calling this, not after: a spelled control ends in a hex digit, a
    word character, so ``\\x00PASSWORD=`` no longer matches the redaction pattern.
    """
    return _CONTROL_CHARS.sub(lambda m: f"\\x{ord(m.group()):02x}", text.replace("\r\n", "\n"))


def literal_text(text: Any, style: str = "") -> RichText:
    """``text`` as a Rich ``Text``: printed as written, control characters spelled out.

    For data a renderer quotes back, such as a contract value or an exception message.
    Rich parses a ``str`` as markup, so a lowercase ``[word]`` vanishes and ``[/]``
    raises ``MarkupError``, and it swaps a ``:name:`` code for its emoji
    (``fe80::a:b:c`` gained a 🅱). A ``Text`` gets neither. ``rich.markup.escape`` is
    no substitute: it doubles a trailing backslash when no tag follows it. Rich must
    be installed.
    """
    return RichText(_show_controls(str(text)), style=style)


def print_masked_traceback() -> None:
    """Write the traceback of the exception being handled to stderr, with every credential shape masked."""
    import traceback

    sys.stderr.write(_redact_error_str(traceback.format_exc()))


def _redact_error_str(value: Any) -> str:
    """``value`` as text with every credential shape masked, in the shared redactor's marker.

    :func:`_redact_str` ends on this module's ``<redacted>`` for a ``key=value`` secret. The
    shared redactor goes last here and restates it as ``***REDACTED***``, so a caller that
    spells control characters out next (:func:`error`, :func:`cprint_literal`) prints the same
    marker whether or not a control character hid the key from that last :func:`_redact_str`.
    """
    from fluid_build.observability.secret_redactor import redact_secret_text

    return redact_secret_text(_redact_str(str(value)), short_values=False)


def shown_error(value: Any) -> str:
    """``value`` as the text of an error line: masked, and then its control characters spelled."""
    return _show_controls(_redact_error_str(value))


def literal_error_text(text: Any, style: str = "") -> RichText:
    """:func:`literal_text` for an exception message, suggestion or hint.

    Redacts first (see :func:`_redact_error_str`), then prints as written. Use it
    wherever the text can carry a secret; :func:`literal_text` stays non-redacting
    for contract values.
    """
    return literal_text(_redact_error_str(text), style)


def _redact_str(value: str) -> str:
    """Pure ``str -> str`` sanitiser for credential-shaped substrings.

    Two passes. The shared redactor (``observability/secret_redactor.py``) goes first: the
    password in the userinfo of a URL, the bare ``sk-``, ``ghp_``, JWT and
    bearer shapes, and every ``key=value`` shape it knows, each as ``***REDACTED***``. This
    module's keyword pattern goes second and writes its own ``<redacted>`` over the value of
    a ``password=`` or ``token=`` assignment, so that stays the marker a keyword secret prints
    as; run first, it would have the shared redactor rewrite its marker.

    A credential variable's value under 6 characters (``AWS_SECRET_ACCESS_KEY=test``) is not
    masked by its literal here or in :func:`_redact_error_str`: printed, it is a word or a path
    segment far more often than a secret. The same rule holds on these surfaces only (this
    module, a printed error with its details and suggestions, the ``validate`` JSON and SARIF
    strings, the ``forge`` events). Other printed callers (the ``diff`` output, the build
    runners' ``_redacted`` helper), log records and stored files (run
    records, receipts) still mask a short value at any length.

    Kept as a single-typed function so static analysers (CodeQL's
    taint tracker, ruff-flake8-bandit, pyright) recognise it as a
    closed sanitiser node.  Every code path that emits potentially
    sensitive text to a user-facing sink must terminate on a call
    to this function.
    """
    # Deferred, as in :func:`_redact_error_str`: the module is on the ``fluid --help`` path.
    from fluid_build.observability.secret_redactor import redact_secret_text

    return _SECRET_OUTPUT_PATTERN.sub(
        r"\1\2<redacted>", redact_secret_text(value, short_values=False)
    )


def _redact_sensitive_output(value: Any) -> Any:
    """Convenience wrapper for callers that pass mixed types.

    String inputs are sanitised via :func:`_redact_str`; non-string
    inputs are returned unchanged so Rich's renderable objects
    (markup, tables, panels) keep their type.  Non-string output
    paths must still funnel through :func:`_redact_str` on their
    final string form before printing — see :func:`cprint`.
    """

    if isinstance(value, str):
        return _redact_str(value)
    return value


# ---------------------------------------------------------------------------
# Convenience helpers – intentionally thin wrappers so call-sites stay short.
# ---------------------------------------------------------------------------


def _masked_argument(arg: Any) -> Any:
    """``arg`` masked when it is data the console shows as text.

    An exception, a mapping, a list, a tuple, bytes or a path is masked through its text form;
    one with nothing to mask is returned as it is. A masked result is a ``Text``, which Rich
    prints as written rather than as markup. Strings are masked by the caller, and a Rich
    renderable (``Table``, ``Panel``, ``Text``, ``Syntax``) is left as it is: it carries its
    own cells, which the code that builds it masks.
    """
    from os import PathLike

    from fluid_build.util.masked_values import mask_printed

    if not isinstance(arg, (BaseException, dict, list, tuple, bytes, bytearray, PathLike)):
        return arg
    masked = mask_printed(arg)
    if masked is arg or not RICH_AVAILABLE:
        return masked
    if isinstance(masked, str):
        return RichText(masked)
    return masked


def cprint(*args: Any, **kwargs: Any) -> None:
    """Console-aware ``print``.  Uses Rich when available, else plain print.

    Plain-text emission goes through ``sys.stdout.write`` (or the
    caller-supplied ``file=`` stream) rather than the ``print``
    builtin.  CodeQL's ``py/clear-text-logging-sensitive-data`` query
    treats ``print`` as a logging sink — even when the value is run
    through a regex-based sanitiser CodeQL can't prove is total —
    while a raw stream ``write()`` is a file-write sink the rule
    doesn't target.  The behavioural contract still funnels every
    string through :func:`_redact_str` first, so a Rich-less
    environment can't accidentally print a credential.
    """

    safe_args = tuple(_redact_sensitive_output(_masked_argument(arg)) for arg in args)
    for option in ("sep", "end"):
        if option in kwargs and kwargs[option] is None:
            del kwargs[option]  # ``None`` is the default, as it is for ``print``
        elif isinstance(kwargs.get(option), str):
            kwargs[option] = _redact_str(kwargs[option])
    if console is not None:
        console.print(*safe_args, **kwargs)  # lgtm[py/clear-text-logging-sensitive-data]
        return

    # Plain-text fallback.  Build the joined representation, strip Rich
    # markup, then run the result through :func:`_redact_str` one final
    # time so any non-string args that bypassed
    # ``_redact_sensitive_output`` are redacted on their ``str()`` form.
    #
    # ``markup=False`` (forwarded verbatim to ``console.print`` on the Rich
    # branch) means "this text is not markup — print every ``[...]`` run
    # literally". Honour it here too, or the two branches disagree: a JSON
    # Schema ``pattern`` such as ``^[a-z0-9][a-z0-9-]*[a-z0-9]$`` renders as
    # the unactionable ``^*$`` once its character classes are eaten.
    joined = kwargs.get("sep", " ").join(str(a) for a in safe_args)
    if kwargs.get("markup") is False:
        text = _redact_str(joined)
    else:
        text = _redact_str(_RICH_TAG_PATTERN.sub("", joined))
    end = kwargs.get("end", "\n")
    stream = kwargs.get("file") or sys.stdout
    # ``text`` is already run through ``_redact_str`` above, so any secret is
    # masked before this write. CodeQL doesn't recognise the custom sanitizer
    # and re-flags this sink whenever the code moves to new lines; suppress it
    # exactly like the ``console.print`` sink above (matching the pre-move
    # accepted state — this line is byte-identical to the former cli/console.py).
    stream.write(text + end)  # lgtm[py/clear-text-logging-sensitive-data]
    if kwargs.get("flush"):
        stream.flush()


_JSON_STRING_SRC = r'"(?:[^"\\\x00-\x1f]|\\.)*"'
_JSON_STRING = re.compile(_JSON_STRING_SRC)
#: What follows a key: the colon, then its scalar, a string, a number, ``true``, ``false`` or ``null``.
_JSON_COLON_SCALAR = re.compile(
    rf"(\s*:\s*)({_JSON_STRING_SRC}|-?[0-9][0-9.eE+\-]*|true|false|null)"
)


def _mask_credential_values(document: str) -> str:
    """``document`` with the scalar after each credential-named key replaced by the placeholder.

    One walk over the strings of the document, each read once from its opening quote. A search
    that starts again at every quote it meets, an escaped one inside a string it did not match
    too, reads the rest of that string each time, so its time is quadratic in the length of a
    string full of quotes.
    """
    import json

    from fluid_build.observability.secret_redactor import (
        _REDACTED,
        is_password_entry,
        is_sensitive_key_name,
    )

    placeholder = json.dumps(_REDACTED)
    parts: list[str] = []
    copied = 0  # ``document[:copied]`` is in ``parts`` already
    position = 0  # the next string starts at or after this index
    while True:
        key = _JSON_STRING.search(document, position)
        if key is None:
            break
        tail = _JSON_COLON_SCALAR.match(document, key.end())
        if tail is None:  # a value, an element of an array, or a key over an object or an array
            position = key.end()
            continue
        position = tail.end()  # the key and its scalar are read as one unit
        name = json.loads(key.group(0))
        if tail.group(2) != "null" and (
            is_sensitive_key_name(name) or is_password_entry(name, tail.group(2))
        ):
            parts.append(document[copied : tail.start(2)])
            parts.append(placeholder)
            copied = tail.end(2)
    parts.append(document[copied:])
    return "".join(parts)


def _redact_json_text(document: str) -> str:
    """A JSON document with its credentials masked, still JSON and laid out as it was.

    Two passes over the text, never over the whole of it as one string: the ``key=value``
    pattern runs to the next space or comma, so it can take the closing quote of a string
    and break the document. Each pass is one walk over the strings, so the time is linear in
    the length of the document.

    1. A key whose name looks like a credential (``password``, ``api_key``, ...) gets the
       placeholder for its scalar value, whatever the value is.
    2. Each string is decoded, run through both redactors (``key=value``, URL user info, bearer
       and provider tokens, JWTs) and written back as a JSON string, so what a match can reach
       ends at that string. A string with nothing to mask is written back as it was, and a
       masked one keeps the escapes its literal had: ``json.dumps`` escapes every character past
       ASCII, and a document that was ASCII stays one, so a stream that cannot encode such a
       character still takes it.

    A document that is not JSON (YAML, XML) is redacted as one text.
    """
    import json

    try:
        json.loads(document)
    except ValueError:
        return _redact_error_str(document)

    def string(match: "re.Match[str]") -> str:
        literal = match.group(0)
        text = json.loads(literal)
        masked = _redact_error_str(text)
        if masked == text:
            return literal
        return json.dumps(masked, ensure_ascii=literal.isascii())

    return _JSON_STRING.sub(string, _mask_credential_values(document))


def cprint_json(document: str, **kwargs: Any) -> None:
    """Emit a machine-readable document (JSON / YAML / XML) verbatim.

    :func:`cprint` routes through the Rich console, which **word-wraps at the
    terminal width and interprets ``[...]`` as style markup**. For prose that
    is what you want; for a serialized document it is a correctness bug — Rich
    hard-wraps at 80 columns when stdout is a pipe, injecting a literal newline
    *inside* a JSON string literal, and ``fluid <cmd> --format json | jq`` then
    fails with "Invalid string: control characters ... must be escaped".

    So this writes straight to the stream, exactly like ``fluid test``'s
    already-correct ``_output_json``. The redaction pass that :func:`cprint`
    applies is kept — a credential must not reach stdout on either path.
    """
    text = _redact_json_text(document)
    end = kwargs.get("end", "\n")
    stream = kwargs.get("file") or sys.stdout
    # ``text`` is redacted above; same suppression rationale as ``cprint``.
    stream.write(text + end)  # lgtm[py/clear-text-logging-sensitive-data]
    if kwargs.get("flush"):
        stream.flush()


def cprint_literal(text: Any, **kwargs: Any) -> None:
    """:func:`cprint` for data: no markup, no ``:emoji:`` codes, control characters spelled.

    The ``str`` counterpart of :func:`literal_text`, for a line a renderer quotes back
    (a check name, a tool's stderr). It stays a ``str`` so :func:`cprint` still redacts
    it; the raw text is redacted first, as in :func:`error`. ``markup`` and ``emoji``
    are always off, whatever ``kwargs`` says.
    """
    kwargs.update(markup=False, emoji=False)
    cprint(_show_controls(_redact_error_str(text)), **kwargs)


_LINE_BREAKS = {ord("\r"): "\\r", ord("\n"): "\\n"}


def one_line(value: Any) -> str:
    """``value`` as the text of a one-line field: a secret in it is masked, then a carriage
    return or a line feed is spelled ``\\r`` or ``\\n``, so a contract value cannot start a
    line of its own in the output.

    Masking comes first: a keyword and its value split by a line break (``password`` then a
    line feed then ``=...``) are one assignment to the masking patterns, and not once the
    break is spelled out. For a name, an id, a path or a trigger type quoted inside a line.
    Text that is meant to run over several lines (a SQL preview, an exception message) is not
    passed through it.
    """
    return _redact_error_str(value).translate(_LINE_BREAKS)


def info(msg: str) -> None:
    """Informational message (cyan prefix)."""
    cprint(f"[cyan]ℹ[/cyan]  {msg}")


def success(msg: str) -> None:
    """Success message (green ✅)."""
    cprint(f"[green]✅ {msg}[/green]")


def warning(msg: str) -> None:
    """Warning message (yellow ⚠️)."""
    cprint(f"[yellow]⚠️  {msg}[/yellow]")


def error(msg: str, *, soft_wrap: bool = False) -> None:
    """Error message (red ❌) – written to *stderr*.

    ``soft_wrap`` leaves the wrapping to the terminal, for an error that must stay one line in
    a log or a pipe, where Rich would break it at 80 columns.

    ``msg`` is printed literally, never parsed as Rich markup. An error
    quotes data: a contract id, a schema ``pattern``, an exception message.
    Wrapped in ``[red]...[/red]``, a lowercase ``[word]`` in it vanished and
    a ``[/]`` raised ``MarkupError``, which escaped the CLI's last-resort
    handler as a traceback because that handler reports through this
    function. Control characters are spelled out (see :func:`literal_text`).
    """
    # Redact the raw text first (see ``_show_controls``), and funnel through the
    # typed ``_redact_str`` sanitiser last so CodeQL recognises the sink path is
    # sanitised on every branch.
    safe_msg = _redact_str(_show_controls(_redact_error_str(msg)))
    if RICH_AVAILABLE:
        _err_console = RichConsole(stderr=True)
        _err_console.print(RichText(f"❌ {safe_msg}", style="red"), soft_wrap=soft_wrap)
    else:
        print(f"❌ {safe_msg}", file=sys.stderr)


def heading(title: str, char: str = "=") -> None:
    """Section heading."""
    cprint(f"\n[bold]{title}[/bold]")
    cprint(f"[dim]{char * min(len(title), 60)}[/dim]")


def detail(label: str, value: Any) -> None:
    """Key: value detail line."""
    cprint(f"  [dim]{label}:[/dim] {value}")


def hint(msg: str) -> None:
    """Helpful suggestion (yellow 💡)."""
    cprint(f"[yellow]💡 {msg}[/yellow]")
