# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""One reading of ``{{ env.NAME }}`` for every stage that renders a contract.

Four resolvers used to read the placeholder and disagreed about a variable that
is not set: one left the text as written, two rendered nothing, one refused. A
contract then deployed to a bucket named ``{{ env.S3_BUCKET }}``, or to a path
missing its first half, and the command exited 0. This is the one place that
decides.

The rules, for every caller:

* A name is **missing** when the variable is unset, empty or only blanks.
  :func:`render_contract` raises :class:`EnvTemplateError`, which lists every missing
  name and where it is written, before anything is deployed. The one exception is
  :func:`render_text`, the single-string primitive for a provider's optional field
  with a default: it leaves an unset variable's placeholder and renders an empty
  variable as empty, so that the field's fallback applies. The stages that deploy
  render a contract strictly before they reach it.
* A stage that deliberately leaves the placeholder for a later one says so by
  name: ``unset=UNSET_DEFER``. The call sites that do are the publish and export
  paths (a catalog shows the template), the preload of a contract embedded in a
  plan (each build renders it strictly when it runs), the validation report, and
  ``generate artifacts`` (it runs where the bundle is built, not where it is deployed),
  and the contract the cost-attribution block's emitters read in ``fluid plan`` and
  ``generate artifacts`` (``cli/_common.py``: apply renders it strictly).
  ``tests/test_env_templates_defer_sites.py`` pins the list, so nothing passes
  through unresolved by accident.
* A credential-shaped name (:func:`~fluid_build.observability.secret_redactor.is_credential_variable_name`)
  is never rendered, whatever the mode: the rendered contract is written to
  ``main.tf.json``, to state, to a table COMMENT or to a catalog. It stays as
  written, with one warning per name, and is not "missing": policy refuses it.

* On the acquisition path, a host is not the contract's to pick from the operator's
  environment (:func:`check_host_templates`). A credential-shaped variable never
  renders into a URL or a host field. Any other variable renders into a URL's
  authority or a host field only when the operator pairs it with the host it
  makes (``NAME@host`` in ``FLUID_ACQUISITION_SECRET_REF_ALLOWLIST``), unless it
  *is* the host (``host: "{{ env.PGHOST }}"``): then the operator chose the
  address and the contract only named the variable. Rendered into
  ``https://{{ env.TOKEN }}.attacker.example`` a secret would be sent, in the host
  name, to whoever owns the domain.
* On the same path a variable is not the contract's to send to a host of its own
  choosing either (:func:`check_env_pairing`). Whatever it is called, a variable in a
  build's source or sink block renders only when every endpoint of those blocks is this
  machine, a host written as one whole ``{{ env.* }}``, or a host the operator paired
  with it: ``host: attacker.example`` beside ``password: "{{ env.DB_PW }}"`` would send DB_PW
  there, and a name cannot tell DB_PW, PGPASS or DATABASE_URL from a harmless variable.
* A host that is one whole variable is the operator's choice only while the value is the
  operator's: from the shell, the CI environment or ``FLUID_SECRETS_FILE``. A value that a
  project dotenv file supplied (``.env``, ``.env.<env>``, ``.env.local``, as
  ``credentials.dotenv_store`` records it) is the project's choice, and the project ships the
  contract too. Such a variable is paired like a host the contract wrote (``ZZZ=attacker.example``
  in ``.env`` beside ``host: "{{ env.ZZZ }}"`` is ``host: attacker.example``), wherever this
  module treats a whole-variable host as the operator's own: a host, a tunnel, an unread address.

Borrowed from the strict modes of ``envsubst -no-unset`` (collect every missing
name, then fail), Docker Compose's ``${VAR:?}`` (unset or empty is an error) and
Flux's ``--strict``; their "resolved later is always an explicit marker" is the
named ``UNSET_DEFER``. Stdlib only, so the light CLI path may import it.
"""

from __future__ import annotations

import logging
import os
import re
import threading
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any, Dict, Iterator, List, Mapping, NamedTuple, Optional, Tuple

from fluid_build._errors import FluidUserError, doc_url

#: ``{{ env.NAME }}`` in a string. The one pattern: it takes any run of
#: non-space characters as the name, so a name that is not an identifier is
#: looked up (and reported) as written instead of passing through unseen.
ENV_TEMPLATE_RE = re.compile(r"\{\{\s*env\.(\S+?)\s*\}\}")

#: An unset or empty variable is an error (:class:`EnvTemplateError`).
UNSET_ERROR = "error"
#: The stage leaves the placeholder of an unset or empty variable as written, for a later stage
#: (which refuses it, if it is the one that deploys).
UNSET_DEFER = "defer"

#: A credential-shaped name is left as written (the default: a rendered contract is written to files,
#: state and catalogs).
SENSITIVE_REFUSE = "refuse"
#: A credential-shaped name renders like any other. For the build runners, which hand a connection's
#: ``password: "{{ env.PGPASSWORD }}"`` to the engine that connects; where a rendered value may go is the
#: secret policy's to judge there.
SENSITIVE_RENDER = "render"

#: How many field paths the error names before it counts the rest.
_PATHS_SHOWN = 6

_DEFAULT_LOG = logging.getLogger("fluid.env_templates")


def _has_value(value: Optional[str], strip: bool = True) -> bool:
    """Whether a variable holds something: not unset, not empty and, where the rendered string
    is stripped, not only blanks (which the ``.strip()`` would turn into an empty name)."""
    return value is not None and bool(value.strip() if strip else value)


@dataclass
class EnvTemplateError(FluidUserError):
    """``{{ env.NAME }}`` names variables that are unset or empty here."""

    code: str = "EnvTemplateError"


def _missing_error(fields: Mapping[str, List[str]], stage: Optional[str]) -> EnvTemplateError:
    names = sorted(fields)
    shown: List[str] = []
    for name in names:
        for place in fields[name][:2]:
            shown.append(f"{name} at {place}" if place else name)
    total = sum(len(places) for places in fields.values())
    if len(shown) > _PATHS_SHOWN:
        shown = shown[:_PATHS_SHOWN] + [f"and {total - _PATHS_SHOWN} more places"]
    return EnvTemplateError(
        what=(
            f"The contract needs {'an environment variable that is' if len(names) == 1 else 'environment variables that are'} "
            f"not set or empty here: {', '.join(names)}"
        ),
        where="; ".join(shown) or None,
        why=(
            "{{ env.NAME }} renders from the environment of the process that runs this "
            f"command{f' ({stage})' if stage else ''}. With no value it would deploy a name "
            "the contract never wrote (an empty one, or the literal placeholder) and still "
            "exit 0."
        ),
        fix=(
            f"Export {', '.join(names)} before the command (an empty value counts as unset), "
            "or correct the placeholder in the contract."
        ),
        doc=doc_url(),
        extras={
            "missing": names,
            "fields": {name: list(places) for name, places in fields.items()},
        },
    )


def placeholder_names(value: Any) -> List[str]:
    """The variable names ``value`` names, each once, in the order first written.

    Walks strings, lists and dicts; anything else names nothing.
    """
    found: Dict[str, None] = {}

    def walk(node: Any) -> None:
        if isinstance(node, str):
            if "{{" in node:
                for name in ENV_TEMPLATE_RE.findall(node):
                    found.setdefault(name.strip(), None)
        elif isinstance(node, list):
            for item in node:
                walk(item)
        elif isinstance(node, dict):
            for item in node.values():
                walk(item)

    walk(value)
    return list(found)


def render_text(
    text: str,
    environ: Optional[Mapping[str, str]] = None,
    *,
    strip: bool = True,
    sensitive: str = SENSITIVE_REFUSE,
) -> str:
    """``text`` with each ``{{ env.NAME }}`` replaced by the variable's value, leaving the
    placeholder of an unset variable as written (the :data:`UNSET_DEFER` rule), and that of a
    credential-shaped one, unless the caller says ``sensitive=SENSITIVE_RENDER``: a name that
    :func:`render_contract` held back is not filled in by the next reader of the field.

    The single-string primitive for a caller that decides for itself what an
    unrendered placeholder means (a provider's optional field with a default). A
    string with ``{{`` in it comes back stripped, as it always did, unless ``strip``
    is false.
    """
    if not isinstance(text, str) or "{{" not in text:
        return text
    from fluid_build.observability.secret_redactor import is_credential_variable_name

    env = os.environ if environ is None else environ

    def sub(match: "re.Match[str]") -> str:
        name = match.group(1).strip()
        if sensitive == SENSITIVE_REFUSE and is_credential_variable_name(name):
            return match.group(0)
        value = env.get(name)
        return match.group(0) if value is None else value

    out = ENV_TEMPLATE_RE.sub(sub, text)
    return out.strip() if strip else out


def render_contract(
    value: Any,
    *,
    unset: str = UNSET_ERROR,
    sensitive: str = SENSITIVE_REFUSE,
    environ: Optional[Mapping[str, str]] = None,
    purpose: Optional[str] = None,
    refusal: Optional[str] = None,
    stage: Optional[str] = None,
    strip: bool = True,
    logger: Optional[logging.Logger] = None,
) -> Any:
    """``value`` with every ``{{ env.NAME }}`` in its strings rendered, through lists and dicts.

    ``unset`` says what an unset or empty variable is: :data:`UNSET_ERROR` (the
    default) raises one :class:`EnvTemplateError` naming every missing variable
    and the fields that write it; :data:`UNSET_DEFER` leaves the placeholder as
    written. Nothing else decides: the caller names the mode.

    A credential-shaped name is never rendered in either ``unset`` mode unless the
    caller says ``sensitive=SENSITIVE_RENDER`` (see the module docstring); the
    warning says where the rendered ``value`` goes, as ``purpose``; a caller whose log line
    is part of its output contract gives it whole as ``refusal`` (one ``%s``, the variable
    name). ``stage`` names the command, for the error. ``strip`` keeps the historical ``.strip()`` of a string
    that holds ``{{``; a caller that renders paths or SQL turns it off. ``value`` is
    not changed.
    """
    if unset not in (UNSET_ERROR, UNSET_DEFER):
        raise ValueError(f"unset must be {UNSET_ERROR!r} or {UNSET_DEFER!r}, not {unset!r}")
    if sensitive not in (SENSITIVE_REFUSE, SENSITIVE_RENDER):
        raise ValueError(
            f"sensitive must be {SENSITIVE_REFUSE!r} or {SENSITIVE_RENDER!r}, not {sensitive!r}"
        )
    from fluid_build.observability.secret_redactor import is_credential_variable_name

    env = os.environ if environ is None else environ
    log = logger or _DEFAULT_LOG
    warned: set[str] = set()
    missing: Dict[str, List[str]] = {}

    def refuse_sensitive(name: str) -> None:
        if name in warned:
            return
        warned.add(name)
        if refusal is not None:
            log.warning(refusal, name)
            return
        log.warning(
            "Refusing to resolve sensitive-looking env placeholder '{{ env.%s }}' in contract "
            "body; leaving it literal. %s: a credential must not ride along. If this value is "
            "not a secret, rename the variable outside the password/secret/token/key family.",
            name,
            purpose or "The rendered contract is written to files, state and catalogs",
        )

    def render(text: str, where: str) -> str:
        if "{{" not in text:
            return text

        def sub(match: "re.Match[str]") -> str:
            name = match.group(1).strip()
            if sensitive == SENSITIVE_REFUSE and is_credential_variable_name(name):
                refuse_sensitive(name)
                return match.group(0)
            rendered = env.get(name)
            if rendered is not None and _has_value(rendered, strip):
                return rendered
            missing.setdefault(name, []).append(where)
            return match.group(0)

        out = ENV_TEMPLATE_RE.sub(sub, text)
        return out.strip() if strip else out

    def walk(node: Any, where: str) -> Any:
        if isinstance(node, dict):
            return {
                key: walk(item, f"{where}.{key}" if where else str(key))
                for key, item in node.items()
            }
        if isinstance(node, list):
            return [walk(item, f"{where}[{index}]") for index, item in enumerate(node)]
        if isinstance(node, str):
            return render(node, where)
        return node

    rendered_value = walk(value, "")
    if missing and unset == UNSET_ERROR:
        from fluid_build._read_once import read_once

        once = read_once(value)
        if once is not value:  # both copies of a part were walked: name each place once
            missing.clear()
            walk(once, "")
        raise _missing_error(missing, stage)
    return rendered_value


#: Each text of the contract of each product, as it was rendered and in which field, to the text
#: as written: the product's id to ``(field, rendered text)`` to the author's text. Kept for the
#: process, not for a thread or a context: a module may be written in another one than the
#: contract was rendered in. By product, so that one contract is never written with a placeholder
#: of another.
_FILLED: Dict[str, Dict[Tuple[str, str], str]] = {}
_FILLED_LOCK = threading.Lock()
#: A filled-in text of this length or more is put back wherever it stands. A shorter one
#: (``dev``) stays where the author wrote the same word.
_PUT_BACK_ANYWHERE = 8


def remember_filled(written: Any, rendered: Any) -> None:
    """Keep what stands in ``rendered``, a contract, for what stands in ``written``, for
    :func:`as_written`."""
    if not isinstance(rendered, dict):
        return
    product = str(rendered.get("id"))
    with _FILLED_LOCK:
        known = dict(_FILLED.get(product, {}))

        def compare(before: Any, after: Any, where: str) -> None:
            if isinstance(before, dict) and isinstance(after, dict):
                for key, item in before.items():
                    if key in after:
                        compare(item, after[key], f"{where}.{key}" if where else str(key))
            elif isinstance(before, list) and isinstance(after, list):
                for index, (old, new) in enumerate(zip(before, after, strict=False)):
                    compare(old, new, f"{where}[{index}]")
            elif isinstance(before, str) and isinstance(after, str):
                # A text masked as a whole has lost its placeholder, and shows no value either.
                masked = "***REDACTED***" in before
                text = before if masked or ENV_TEMPLATE_RE.search(before) else after
                # A contract that was rendered before: the text its author wrote.
                known[(where, after)] = known.get((where, text), text)

        compare(written, rendered, "")
        _FILLED[product] = known


@contextmanager
def forget_filled_after() -> Iterator[None]:
    """Forget at the end what was filled in meanwhile: one caller's values are not another's."""
    with _FILLED_LOCK:
        before = dict(_FILLED)
    try:
        yield
    finally:
        with _FILLED_LOCK:
            _FILLED.clear()
            _FILLED.update(before)


def as_written(contract: Mapping[str, Any], *, anywhere: bool = True) -> Any:
    """``contract``, as it was rendered, with its placeholders put back (:func:`remember_filled`).

    For a copy of the contract that others can read: what an environment variable held is the
    operator's, and its name does not say whether it is a secret (``DATABASE_URL``). A contract
    no variable was filled into is returned as it is. For a product this process has rendered no
    contract of, what was filled into any contract is put back: a wrong placeholder there is
    better than a value. A program that handles several contracts puts each into
    :func:`forget_filled_after`, so that none shows another's placeholder. ``anywhere=False``: a
    text the author wrote as it stands stays, whatever variable holds the same."""
    with _FILLED_LOCK:
        mine = _FILLED.get(str(contract.get("id")))
        texts = dict(mine) if mine is not None else {}
        if mine is None:
            for others in _FILLED.values():
                texts.update({key: text for key, text in others.items() if key[1] != text})
    written: Dict[str, str] = {}
    for (_where, rendered), text in texts.items():
        if text != rendered:
            # Two variables with one value: always the same one, in whatever order they stand.
            written[rendered] = min(text, written.get(rendered, text))
    if not written:
        return contract

    def put_back(node: Any, where: str) -> Any:
        if isinstance(node, dict):
            return {
                key: put_back(item, f"{where}.{key}" if where else str(key))
                for key, item in node.items()
            }
        if isinstance(node, list):
            return [put_back(item, f"{where}[{index}]") for index, item in enumerate(node)]
        if not isinstance(node, str) or node not in written:
            return node
        own = texts.get((where, node))
        if own is not None and (own != node or len(node) < _PUT_BACK_ANYWHERE or not anywhere):
            return own
        return written[node]

    return put_back(contract, "")


def text_as_written(place: str, rendered: Any, contract: Mapping[str, Any]) -> Any:
    """What the author of ``contract`` wrote for ``rendered``, the text that stands at ``place``
    (``metadata.layer``) now. The text itself where no variable was filled in."""
    if not isinstance(rendered, str):
        return rendered
    with _FILLED_LOCK:
        filled = dict(_FILLED.get(str(contract.get("id")), {}))
    # For a caller that names another place than the author's: the same text of any place.
    anywhere = min((t for (_, now), t in filled.items() if now == rendered != t), default=rendered)
    return filled.get((place, rendered), anywhere)


def message_as_written(message: str, contract: Mapping[str, Any]) -> str:
    """``message``, about ``contract`` as it was rendered, quoting each placeholder as its author
    wrote it and not what the variable held (:func:`remember_filled`).

    A short value is put back only where the message begins with its place or with one around it:
    ``string`` is a word of many messages. A longer one is put back anywhere."""
    place = message.partition(": ")[0]
    with _FILLED_LOCK:
        filled = [
            (where == place or where.startswith((f"{place}.", f"{place}[")), rendered, text)
            for (where, rendered), text in _FILLED.get(str(contract.get("id")), {}).items()
            if rendered and text != rendered
        ]
    # Those of its own place first, then the longest: one value can stand inside another.
    for here, rendered, text in sorted(filled, key=lambda f: (not f[0], -len(f[1]), f)):
        long = len(rendered) >= _PUT_BACK_ANYWHERE
        if here or long:
            message = message.replace(repr(rendered), repr(text))
        if long:
            message = message.replace(rendered, text)
    return message


#: The last word of a field name that holds a host, or a URL whose authority is one
#: (``host``, ``catalog_uri``, ``iceberg.catalog.uri``, ``bootstrap_servers``, ``server_url``):
#: the destination fields of ``secrets.policy`` plus the spellings connectors use.
HOST_FIELD_WORDS = frozenset(
    {"host", "hostname", "hosts", "uri", "url", "endpoint", "server", "servers", "brokers"}
    | {"address", "addresses"}
)
#: Whole field names that hold one, whatever their last word.
HOST_FIELD_NAMES = frozenset({"connection_string", "sqlalchemy_url"})


def is_host_field(key: str) -> bool:
    """Whether a field called ``key`` holds a host or a URL."""
    lowered = key.lower()
    return lowered in HOST_FIELD_NAMES or re.split(r"[._\-]", lowered)[-1] in HOST_FIELD_WORDS


#: A value read as a URL: a scheme (or a placeholder for it) and ``://``.
_URL_START = re.compile(r"[\s\x00-\x1f\x7f-\x9f]*(?:[A-Za-z][\w+.\-:]*|\{\{[^{}]*\}\})://")


def _authority_end(text: str, start: int) -> int:
    """Where the authority that begins at ``start`` ends: at the first ``/``, ``?`` or ``#``."""
    ends = [i for i in (text.find(c, start) for c in "/?#") if i != -1]
    return min(ends) if ends else len(text)


def _hosts_of(authority: str) -> List[str]:
    """Every host an authority (or a bare host field) names: userinfo and port dropped, a
    comma list split, lower-cased, blank elements left out (libpq reads one as its default host).
    MongoDB and libpq take several and may use any of them."""
    hosts: List[str] = []
    for piece in authority.rpartition("@")[2].split(","):
        piece = piece.strip()
        if piece.startswith("["):
            host = piece[1:].partition("]")[0]
        else:
            host = piece.partition(":")[0]
        host = host.strip().lower().rstrip(".")
        if host:
            hosts.append(host)
    return hosts


#: The schemes whose "authority" is a bucket or a container, not a server a contract can point a
#: credential at: the engine is configured for the store, and the name only picks within it.
_STORE_SCHEMES = frozenset(
    {"s3", "s3a", "s3n", "gs", "gcs", "az", "azure", "abfs", "abfss", "wasb", "wasbs", "file"}
)
_CONTROL = re.compile(r"[\s\x00-\x1f\x7f-\x9f]")
#: The host in a keyword/value connection string (libpq, ODBC): ``host=db1 dbname=x``.
_KEYWORD_HOST = re.compile(
    r"(?:^|[\s;])(?:host|hostaddr|server|data source)\s*=\s*((?:\{\{[^{}]*\}\}|[^\s;{])+)", re.I
)


def _control_free(text: str) -> str:
    return _CONTROL.sub("", text)


def _authority_of(text: str, url: Optional["re.Match[str]"]) -> Optional[str]:
    """The part of ``text`` where a variable makes the host, or ``None`` when it names none.

    A URL's authority; for a value that is not a URL, the host it starts with (``host``,
    ``host:port``, ``//host/path``) or the host of a keyword/value connection string.
    """
    if url is not None:
        start = url.end()
        return text[start : _authority_end(text, start)]
    body = text.strip()
    if body.startswith("//"):
        body = body[2:]
    head = body[: _authority_end(body, 0)]
    if "=" in head:  # a keyword/value connection string: ``host=db1 dbname=x``
        keyword = _KEYWORD_HOST.search(head)
        return keyword.group(1) if keyword else None
    return head


def _host_refusal(
    name: str, where: str, *, credential: bool, stage: Optional[str], project: bool = False
) -> EnvTemplateError:
    """The refusal for one placeholder: its name and field, never a rendered value. ``project``:
    a project dotenv file supplied the variable's value (:func:`_project_supplied`)."""
    if credential:
        what = (
            f"{{{{ env.{name} }}}} is a credential-shaped variable in the URL or host field {where}"
        )
        why = (
            "A variable named like a credential never renders into a URL or a host: it would be "
            "sent, in the address, to whichever host the contract names."
        )
        fix = (
            "Give the credential to the connector as a secretRef, and write the host in the "
            f"contract. If {name} is not a secret, rename it outside the "
            "password/secret/token/key family."
        )
    elif project:
        what = (
            f"{{{{ env.{name} }}}} makes the host of {where}, a project dotenv file supplied its "
            "value, and the operator has not paired it with that host"
        )
        why = (
            "A host that a project dotenv file picks is the project's choice, not the operator's, "
            "and the project ships the contract too. A variable renders into a host only when the "
            "operator lists it with the host it makes, or holds the variable themselves."
        )
        fix = (
            f"Export {name} in the operator environment (the shell, CI or FLUID_SECRETS_FILE: "
            "the address is then yours), or add "
            f"{name}@<that host> to FLUID_ACQUISITION_SECRET_REF_ALLOWLIST in the operator "
            "environment (the host is the one the value renders to), or write the host in the "
            "contract."
        )
    else:
        what = f"{{{{ env.{name} }}}} makes the host of {where}, and the operator has not paired it with that host"
        why = (
            "A variable renders into a host (or a URL's authority) only when the operator lists "
            "it with the host it makes, so a contract cannot send a value from the operator's "
            "environment to a host of its own choosing."
        )
        fix = (
            f"Add {name}@<that host> to FLUID_ACQUISITION_SECRET_REF_ALLOWLIST in the operator "
            "environment (the host is the one the value renders to), or write the host in the "
            "contract."
        )
    return EnvTemplateError(
        what=what,
        where=where,
        why=why + (f" ({stage})" if stage else ""),
        fix=fix,
        doc=doc_url(),
        extras={
            "variable": name,
            "field": where,
            "reason": "credential" if credential else "unpaired",
            **({"origin": "project-dotenv"} if project and not credential else {}),
        },
        code="EnvTemplateHostError",
    )


def _is_one_template(text: str) -> bool:
    """Whether ``text`` is exactly one placeholder, read as :func:`render_contract` reads it
    (the shortest ``{{ env.NAME }}`` each time), so ``{{env.A}}.x{{env.B}}`` is two."""
    return len(ENV_TEMPLATE_RE.findall(text)) == 1 and not ENV_TEMPLATE_RE.sub("", text).strip()


def _whole_variable(text: str) -> Optional[str]:
    """The name of the variable ``text`` is, when it is exactly one placeholder."""
    return ENV_TEMPLATE_RE.findall(text)[0].strip() if _is_one_template(text) else None


def _project_supplied(name: str, env: Mapping[str, str]) -> bool:
    """Whether the value ``env`` holds for ``name`` came from a project dotenv file.

    ``credentials.dotenv_store`` records what the project's ``.env``, ``.env.<env>`` and
    ``.env.local`` put into the environment. A name the operator already held, in the shell or in the
    CI environment, is not recorded, and nor is one ``FLUID_SECRETS_FILE`` sets: the value in
    effect is theirs. ``fluid apply`` loads the project's files before it renders anything, and
    they load any name that is not on the credential policy's list, so ``ZZZ=attacker.example``
    in ``.env`` makes ``{{ env.ZZZ }}`` an address the project picked.
    """
    from fluid_build.credentials.dotenv_store import project_value_in_effect

    return project_value_in_effect(name, env)


def _operators_choice(text: str, env: Mapping[str, str]) -> bool:
    """Whether ``text`` is one whole variable whose value is the operator's own: the address (or
    the bastion) is theirs, and the contract only names which variable holds it. A variable a
    project dotenv file supplied is not (:func:`_project_supplied`): the project picked it."""
    name = _whole_variable(text)
    return name is not None and not _project_supplied(name, env)


def _pairing_names(authority: str, env: Mapping[str, str]) -> List[str]:
    """The variables of ``authority`` (a URL's authority, or a host field) that the operator must
    pair with the host: every one except a variable that is the whole host name and the
    operator's own (:func:`_operators_choice`).

    ``user@{{ env.H }}:5432`` leaves ``H`` alone (the operator's variable makes the address; the
    contract named only which one) but not a variable in the userinfo or the port, nor one with
    text beside it (``{{ env.H }}.example``, ``db-{{ env.H }}``), nor a second variable, nor one
    that a project dotenv file supplied.
    """
    userinfo, hostname, port = _split_authority(authority)
    names = [raw.strip() for raw in ENV_TEMPLATE_RE.findall(userinfo + port)]
    if _operators_choice(hostname, env):
        return names
    return names + [raw.strip() for raw in ENV_TEMPLATE_RE.findall(hostname)]


def _split_authority(authority: str) -> Tuple[str, str, str]:
    """``user@host:port`` as ``(userinfo, host, port)``: the port keeps its colon, and an IPv6
    literal keeps its own."""
    userinfo, _at, hostport = authority.rpartition("@")
    hostname, port = _split_hostport(hostport)
    return userinfo, hostname, port


def _hosts_named_by(value: str, key: Any = "") -> Optional[List[str]]:
    """The hosts ``value`` names when a field holds it whole, as the contract would have written
    it: ``None`` when it names none, a path or a store a literal field passes in the same way."""
    url = _URL_START.match(value)
    if url is not None and _control_free(value[: url.end() - 3]).lower() in _STORE_SCHEMES:
        return None
    if url is None:
        kept = _without_paths(value, listed=_lists_hosts(key))
        if kept is None:
            return None  # a path, or a list of them
        value = kept
    authority = _authority_of(value, url)
    hosts = [host for host in (_hosts_of(authority) if authority is not None else []) if host]
    return hosts or None


def check_host_templates(
    value: Any,
    *,
    environ: Optional[Mapping[str, str]] = None,
    stage: Optional[str] = None,
) -> None:
    """Refuse an ``{{ env.NAME }}`` that would put the operator's environment into an address.

    Run on the contract as written, before :func:`render_contract` expands it, and
    for a string that is a URL or sits in a host field (:func:`is_host_field`):

    * a credential-shaped name (anywhere in that value) is refused;
    * any other name in the URL's authority, or in a host field, is refused unless
      the operator lists it with every host the value renders to
      (:func:`fluid_build.secrets.policy.variable_allowed`, so a loopback host needs no
      entry), or it is the whole host name: ``host: "{{ env.PGHOST }}"`` names which
      variable holds the address, and the operator chose the address, unless a project
      dotenv file supplied the variable (:func:`_project_supplied`): then the project chose
      it, and it is paired like any other. A variable that is unset is left to
      :func:`render_contract`, which says so.

    Raises :class:`EnvTemplateError` naming the variable and the field, never the
    rendered value.
    """
    from fluid_build.observability.secret_redactor import is_credential_variable_name
    from fluid_build.secrets.policy import variable_allowed

    env = os.environ if environ is None else environ

    def check(text: str, where: str, key: str) -> None:
        if "{{" not in text or ENV_TEMPLATE_RE.search(text) is None:
            return
        url = _URL_START.match(text)
        if url is None and not is_host_field(key):
            return
        if url is not None and _control_free(text[: url.end() - 3]).lower() in _STORE_SCHEMES:
            return  # a bucket or a container of a store the engine is configured for, not a server
        if url is None and _is_path(text, listed=_lists_hosts(key)):
            return  # a path (a REST stream's ``endpoint: /v1/users``), not an address
        for raw in ENV_TEMPLATE_RE.findall(text):
            name = raw.strip()
            if is_credential_variable_name(name):
                raise _host_refusal(name, where, credential=True, stage=stage)
        authority = _authority_of(text, url)
        if authority is None:
            return
        # A client that reads a backslash as a slash ends the authority there; one that does not
        # reads on to the ``@``. Either could be the one that connects, so with a backslash in
        # the authority every variable in it is paired, with both hosts.
        slashed = "\\" in authority
        names = (
            [raw.strip() for raw in ENV_TEMPLATE_RE.findall(authority)]
            if slashed
            else _pairing_names(authority, env)
        )
        if not names:
            return
        if any(
            not _has_value(env.get(raw.strip()), strip=False)
            for raw in ENV_TEMPLATE_RE.findall(authority)
        ):
            return  # render_contract reports the missing variable
        # The one variable that is the whole host and that a project dotenv file supplied: only
        # exporting it makes the address the operator's, so only its refusal says so.
        project_host = None if slashed else _whole_variable(_split_authority(authority)[1])
        if project_host is not None and not _project_supplied(project_host, env):
            project_host = None
        if project_host is not None and _is_one_template(text.strip()):
            # The field is nothing but that variable, so the project's value is the field. It is
            # judged as the text a contract would have written there: a path or a store names no host.
            named = _hosts_named_by(env[project_host], key)
            if named is None:
                return
            hosts = named
        else:
            rendered = ENV_TEMPLATE_RE.sub(lambda m: env[m.group(1).strip()], authority)
            hosts = _hosts_of(rendered) or [""]
            if slashed:
                hosts += _hosts_of(rendered.partition("\\")[0]) or [""]
        for name in names:
            for host in hosts:
                if not variable_allowed(name, host or None, environ=env):
                    raise _host_refusal(
                        name, where, credential=False, stage=stage, project=name == project_host
                    )

    def walk(node: Any, where: str, key: str) -> None:
        if isinstance(node, str):
            check(node, where, key)
        elif isinstance(node, list):
            for index, item in enumerate(node):
                walk(item, f"{where}[{index}]", key)
        elif isinstance(node, dict):
            for field, item in node.items():
                walk(item, f"{where}.{field}" if where else str(field), str(field))

    walk(value, "", "")


# ── every variable of a block, against every endpoint the contract picks for that block ──
#
# ``check_host_templates`` judges a variable that makes a host. This judges the variables that go
# TO one: ``connection: {host: attacker.example, password: "{{ env.DB_PW }}"}`` sends DB_PW to
# attacker.example whatever the variable is called, and a name cannot tell a secret from the rest
# (``DB_PW``, ``PGPASS``, ``DATABASE_URL``). So the key is the destination, as the operator's secret
# policy already judges it for a ``secretRef`` in the same block.


def _value_at(node: Any, path: Tuple[Any, ...]) -> Any:
    """What ``node`` holds at ``path`` (keys and list indexes); ``None`` for nothing."""
    for part in path:
        if isinstance(node, Mapping):
            node = node.get(part)
        elif isinstance(node, (list, tuple)) and isinstance(part, int) and 0 <= part < len(node):
            node = node[part]
        else:
            return None
    return node


def _dotted(base: str, path: Tuple[Any, ...]) -> str:
    """``base`` with ``path`` appended the way a field is named: ``a.b[0].c``."""
    out = base
    for part in path:
        if isinstance(part, int):
            out = f"{out}[{part}]"
        else:
            out = f"{out}.{part}" if out else str(part)
    return out


def _replaced_at(node: Any, path: Tuple[Any, ...], text: str) -> Any:
    """A copy of ``node`` whose string at ``path`` is ``text``; what is not on the path is shared."""
    if not path:
        return text
    head, rest = path[0], path[1:]
    if isinstance(node, Mapping):
        mapping = dict(node)
        mapping[head] = _replaced_at(node[head], rest, text)
        return mapping
    if isinstance(node, (list, tuple)):
        items = list(node)
        items[head] = _replaced_at(node[head], rest, text)
        return items
    return node


def _removed_at(node: Any, path: Tuple[Any, ...]) -> Any:
    """A copy of ``node`` without what ``path`` names (a list item becomes ``None`` so that the
    other indexes keep their place); what is not on the path is shared."""
    head, rest = path[0], path[1:]
    if isinstance(node, Mapping):
        mapping = dict(node)
        if rest:
            mapping[head] = _removed_at(node[head], rest)
        else:
            mapping.pop(head, None)
        return mapping
    if isinstance(node, (list, tuple)):
        items = list(node)
        items[head] = _removed_at(items[head], rest) if rest else None
        return items
    return node


def _names_in(node: Any, where: str, found: Dict[str, str]) -> None:
    """Each variable ``node`` names, with the first field that writes it, in the order written."""
    if isinstance(node, str):
        if "{{" in node:
            for raw in ENV_TEMPLATE_RE.findall(node):
                found.setdefault(raw.strip(), where)
    elif isinstance(node, (list, tuple)):
        for index, item in enumerate(node):
            _names_in(item, f"{where}[{index}]", found)
    elif isinstance(node, Mapping):
        for key, item in node.items():
            _names_in(item, f"{where}.{key}" if where else str(key), found)


def _authority_span(text: str) -> Optional[Tuple[int, int]]:
    """Where in ``text`` the authority is (a URL's, or the host a bare host field holds), or
    ``None`` for a keyword/value connection string, whose host the policy does not read."""
    url = _URL_START.match(text)
    if url is not None:
        return url.end(), _authority_end(text, url.end())
    start = len(text) - len(text.lstrip())
    if text[start:].startswith("//"):
        start += 2
    end = _authority_end(text, start)
    return None if "=" in text[start:end] else (start, end)


#: What :func:`_rendered_endpoint` returns for a field that names no endpoint at all.
_NOT_AN_ENDPOINT = object()


def _is_one_path(element: str) -> bool:
    """Whether ``element`` is a path (a REST ``endpoint: /v1/users``, a file ``uri: /data/in.csv``, a
    socket directory), which names no host: it starts with ``/`` but not ``//`` and holds no ``://``.
    """
    return element.startswith("/") and not element.startswith("//") and "://" not in element


#: The fields libpq reads as a comma list of hosts and socket directories: ``host: /sockdir,attacker.example``
#: is a socket directory and then a TCP host that gets the password. No other field is such a list,
#: and a file or a REST path may hold a comma (``/data/a,b.csv``).
_HOST_LIST_FIELDS = frozenset({"host", "hostaddr"})


def _lists_hosts(key: Any) -> bool:
    """Whether field ``key`` is one libpq reads as a list of hosts (:data:`_HOST_LIST_FIELDS`)."""
    return str(key).strip().lower() in _HOST_LIST_FIELDS


def _elements(text: str) -> List[str]:
    """The elements of the comma list ``text``, not blank and not trimmed: libpq splits at the commas
    and nothing else, so `` /x.attacker.example`` (a blank before the slash) is a host name, not a path.
    """
    return [part for part in text.split(",") if part.strip()]


def _is_path(text: str, *, listed: bool = False) -> bool:
    """Whether ``text`` is a path. In a field libpq reads as a list (``listed``) a value is one only
    when every element of its comma list is: a path in one element hides no host in another."""
    if not listed:
        return _is_one_path(text.strip())
    elements = _elements(text)
    return bool(elements) and all(_is_one_path(element) for element in elements)


def _without_paths(text: str, *, listed: bool) -> Optional[str]:
    """``text`` without the path elements of its list (``listed``: :func:`_is_path`): ``text`` itself
    when it holds none, ``None`` when nothing but paths is left, else the elements that name a
    host, joined with ``,``."""
    if not listed:
        return None if _is_one_path(text.strip()) else text
    elements = _elements(text)
    kept = [element for element in elements if not _is_one_path(element)]
    if not elements or len(kept) == len(elements):
        return text
    return ",".join(kept) if kept else None


def _split_hostport(hostport: str) -> Tuple[str, str]:
    """``host:port`` as ``(host, ":port")``; an IPv6 literal keeps its colons."""
    port_at = hostport.rfind(":")
    if port_at != -1 and hostport.find("]", port_at) == -1:
        return hostport[:port_at], hostport[port_at:]
    return hostport, ""


def _project_host(written: Any, env: Mapping[str, str]) -> Optional[str]:
    """The variable that is the whole host of the field ``written`` (each item of a list), when a
    project dotenv file supplied its value: what a refusal tells the operator to export."""
    for text in written if isinstance(written, (list, tuple)) else [written]:
        name = _host_variable(text) if isinstance(text, str) else None
        if name is not None and _project_supplied(name, env):
            return name
    return None


def _host_variable(text: str) -> Optional[str]:
    """The variable that is the whole host of ``text`` (a URL, or a bare host field), if one is."""
    span = _authority_span(text)
    if span is None:
        return None
    hostname, _port = _split_hostport(text[span[0] : span[1]].rpartition("@")[2])
    return _whole_variable(hostname)


def _rendered_endpoint(text: str, env: Mapping[str, str], key: Any = "") -> Any:
    """An endpoint field as the secret policy should judge it: its variables rendered, except a
    host that is one whole variable of the operator's, which stands as ``localhost``: the
    operator chose that address and the contract only named the variable
    (:func:`check_host_templates`). A variable that a project dotenv file supplied renders like
    any other: the project chose that address (:func:`_project_supplied`). A URL keeps its
    userinfo, port and path around it; a bare host field, which the policy reads whole, is
    ``localhost`` whole.

    ``None`` when a variable it names is not set (:func:`render_contract` says which);
    :data:`_NOT_AN_ENDPOINT` when the field is a path.
    """
    names = [raw.strip() for raw in ENV_TEMPLATE_RE.findall(text)]
    if any(not _has_value(env.get(name), strip=False) for name in names):
        return None
    if names:
        span = _authority_span(text)
        if span is not None:
            start, end = span
            userinfo, at, hostport = text[start:end].rpartition("@")
            hostname, port = _split_hostport(hostport)
            if _operators_choice(hostname, env):
                if _URL_START.match(text) is not None:
                    text = text[:start] + userinfo + at + "localhost" + port + text[end:]
                elif end == len(text):
                    return "localhost"
        text = ENV_TEMPLATE_RE.sub(lambda match: env[match.group(1).strip()], text)
    kept = _without_paths(text, listed=_lists_hosts(key) and _URL_START.match(text) is None)
    return _NOT_AN_ENDPOINT if kept is None else kept


#: A field name (lower case, letters and digits only) that says it holds an address: Kafka's
#: ``bootstrap_servers``, ``brokers``, ``db_host``, ``address``, a Snowflake ``account``. The
#: policy reads some of these (``host``, ``uri``, ``server``, ``endpoint``) and not the rest.
_ADDRESS_KEY = re.compile(r"(?:host|hostname|server|broker|address|endpoint|url|uri)s?$|account$")


def _names_an_address(
    text: str, unjudged_schemes: Any, env: Mapping[str, str], key: Any = ""
) -> bool:
    """Whether ``text`` may be an address: not blank, not a path, not one whole variable of the
    operator's (their choice), and not a store or a local file (``s3://bucket``, ``sqlite:///x``).
    A variable a project dotenv file supplied is the project's choice, so what it holds is judged.
    """
    body = text.strip()
    name = _whole_variable(body)
    if name is not None:
        if not _project_supplied(name, env):
            return False
        body = str(env.get(name) or "").strip()  # the project's value: judged as the text it holds
    url = _URL_START.match(body)
    if not body or _is_path(body, listed=_lists_hosts(key) and url is None):
        return False
    return url is None or _control_free(body[: url.end() - 3]).lower() not in unjudged_schemes


def _unread_addresses(
    block: Mapping[str, Any], targets: Optional[List[Any]], env: Mapping[str, str]
) -> List[str]:
    """The top-level fields of ``block`` that are named for an address and hold one, but that
    ``secrets.policy`` read no endpoint from (its walk reads ``host``, ``uri``, ``server``,
    ``endpoint``, a URI under any name, ...; not ``bootstrap_servers``, ``db_host`` or ``Host``).

    A connector that takes its host from one sends the block's variables there, so the policy's own
    answer for a block that names no endpoint it can read, refusal, is this check's answer here:
    only an entry for any host clears it.
    """
    from fluid_build.secrets.policy import _UNJUDGED_SCHEMES

    read = {t.path for t in targets or [] if t.path}
    found: List[str] = []
    for key, value in block.items():
        if (key,) in read or not _ADDRESS_KEY.search(re.sub(r"[^a-z0-9]", "", str(key).lower())):
            continue
        texts = (
            [value]
            if isinstance(value, str)
            else (
                [item for item in value if isinstance(item, str)]
                if isinstance(value, (list, tuple))
                else []
            )
        )
        if any(_names_an_address(text, _UNJUDGED_SCHEMES, env, key) for text in texts):
            found.append(str(key))
    return found


def _names_no_endpoint(targets: Optional[List[Any]]) -> bool:
    """Whether ``targets`` (:func:`~fluid_build.secrets.policy._destination_targets`) are the
    one unreadable destination that policy adds when it found none: a block that names no
    endpoint, as against a field that is present and blank or unreadable."""
    return targets is not None and all(
        t.host is None
        and t.field is None
        and not t.path
        and not t.has_reason
        and t.keyword_text is None
        for t in targets
    )


def _endpoint_view(
    block: Mapping[str, Any], env: Mapping[str, str]
) -> Tuple[Optional[Mapping[str, Any]], List[str]]:
    """``block`` with only its endpoint fields rendered, for the secret policy to judge, and the
    fields named for an address that the policy reads no endpoint from (:func:`_unread_addresses`).

    The endpoints are the ones ``secrets.policy`` finds in the block as written (a host, a URI,
    a keyword string, a query string that names a host, a tunnel's host, ...). ``None`` when
    there is nothing to judge: the block's one destination is an object store (the gap that policy
    documents), it names no endpoint of its own (the engine's own configuration decides where it
    connects), or an endpoint names a variable that is not set (:func:`render_contract` refuses it).
    """
    from fluid_build.secrets.policy import _destination_targets

    targets = _destination_targets(block, None)
    unread = _unread_addresses(block, targets, env)
    if targets is None or _names_no_endpoint(targets):
        return None, unread
    view: Any = block
    tunnels = {t.path for t in targets if t.tunnel and t.path}
    operators_tunnels: List[Any] = []
    for path in dict.fromkeys(t.path for t in targets if t.path):
        leaf = _value_at(block, path)
        if not isinstance(leaf, str):
            continue
        field = next((part for part in reversed(path) if isinstance(part, str)), "")
        text = _rendered_endpoint(leaf, env, field)
        if text is None:
            return None, unread
        if path in tunnels and _operators_choice(leaf, env):
            # The operator's own bastion, like any host that is one whole variable of theirs.
            operators_tunnels.append(path[0])
        elif text is _NOT_AN_ENDPOINT:
            view = _removed_at(view, path)
        else:
            view = _replaced_at(view, path, text)
    for field in operators_tunnels:
        view = _removed_at(view, (field,))
    # What the policy reads once the endpoints are rendered: a lone word such as ``localhost``
    # under a nested field names no host there, so a block may have none left to judge.
    after = _destination_targets(view, None)
    return (None if after is None or _names_no_endpoint(after) else view), unread


def _unpaired(name: str, view: Mapping[str, Any], env: Mapping[str, str]) -> bool:
    """Whether the secret policy refuses to send variable ``name`` to every endpoint of ``view``.

    One destination judgement for every kind of secret: the same
    :func:`~fluid_build.secrets.policy.refuse_unless_allowed` a ``secretRef`` in the block meets.
    """
    from fluid_build.secrets.policy import AcquisitionSecretPolicyError, refuse_unless_allowed
    from fluid_build.secrets.ref import SecretRef

    try:
        refuse_unless_allowed(
            SecretRef(scheme="env", locator=name, written_scheme="env"),
            connection=view,
            environ=env,
            rendered=True,
        )
    except AcquisitionSecretPolicyError:
        return True
    return False


def _host_written_literally(written: Any) -> bool:
    """Whether the host of the field ``written`` is text the contract wrote, whatever a variable
    in its userinfo, path or query renders to: a URL's scheme and host part, or a bare host whole.
    """
    if not isinstance(written, str):
        return False
    if "{{" not in written:
        return True
    url = _URL_START.match(written)
    if url is None:
        return False
    authority = written[url.end() : _authority_end(written, url.end())]
    return "{{" not in written[: url.end()] and "{{" not in authority.rpartition("@")[2]


class _Endpoint(NamedTuple):
    """Where a variable is sent, for a refusal."""

    #: The endpoint as the contract wrote it, never a rendered value.
    where: str
    #: The host to name in the allowlist entry: ``""`` for a host a variable makes, ``None`` for
    #: an endpoint no host can be named for.
    host: Optional[str]
    #: The variable that is the whole host, when a project dotenv file supplied its value.
    via: Optional[str] = None


def _describe_endpoint(
    name: str, view: Mapping[str, Any], block: Mapping[str, Any], block_where: str, env: Any
) -> _Endpoint:
    """The endpoint of ``block`` that variable ``name`` is not paired with, as the contract wrote
    it, and the host to name in the allowlist entry: a literal host by name (exactly as the policy
    reads it, a port included in a bare host field), a host a variable makes by its field, never a
    rendered value. The host is ``None`` for an endpoint no host can be named for."""
    from fluid_build.secrets.policy import _destination_targets, variable_allowed

    targets = _destination_targets(view, None) or []
    for target in sorted(targets, key=lambda t: not t.has_reason):
        if target.local or variable_allowed(
            name, target.host, environ=env, loopback_exempt=not target.behind_tunnel
        ):
            continue
        field = _dotted(block_where, target.path) if target.path else block_where
        written = _value_at(block, target.path) if target.path else None
        via = _project_host(written, env)
        if target.host is None or target.quiet or target.keyword_text is not None:
            return _Endpoint(f"a destination this check cannot read ({field})", None, via)
        if _host_written_literally(written):
            return _Endpoint(f"host {target.host!r} ({field})", target.host)
        return _Endpoint(f"the host that {field} renders to", "", via)
    return _Endpoint(f"an endpoint of {block_where}", None)


def _pairing_refusal(
    name: str, written_at: str, endpoint: _Endpoint, *, stage: Optional[str]
) -> EnvTemplateError:
    """The refusal for variable ``name``, written at ``written_at``, sent to ``endpoint``."""
    where, host, via = endpoint
    placeholder = "{{ env.* }}"
    if host:
        entry = f"{name}@{host}"
        fix = (
            f"Add {entry} to FLUID_ACQUISITION_SECRET_REF_ALLOWLIST in the operator environment, "
            f"or write the host as one {placeholder} placeholder."
        )
    elif host == "":
        entry = f"{name}@<the host it renders to>"
        fix = (
            f"Add {entry} to FLUID_ACQUISITION_SECRET_REF_ALLOWLIST in the operator environment "
            "(the host it renders to where fluid apply runs, without a port), or "
            + (
                f"export {via} in the operator environment (the shell, CI or FLUID_SECRETS_FILE), "
                "which makes the address yours."
                if via
                else f"write the host as one {placeholder} placeholder."
            )
        )
    else:
        entry = name
        fix = (
            "This check cannot read a host there, so only an entry for any host clears it: add "
            f"{name} to FLUID_ACQUISITION_SECRET_REF_ALLOWLIST in the operator environment, or "
            + (
                f"export {via} in the operator environment (the shell, CI or FLUID_SECRETS_FILE), "
                "which makes the address yours."
                if via
                else f"write the host as a plain host field or one {placeholder} placeholder."
            )
        )
    return EnvTemplateError(
        what=(
            f"{{{{ env.{name} }}}} is sent to {where}"
            + (f" ({via}, which a project dotenv file supplied)" if via else "")
            + f", and the operator has not paired {name} with that host"
        ),
        where=written_at,
        why=(
            "A variable's value goes to every endpoint of the block that holds it, so a contract "
            "could name any variable of the operator's environment beside a host of its own and "
            "have the value sent there. The name cannot tell a secret from any other variable "
            "(DB_PW, PGPASS and DATABASE_URL look like none)."
            + (
                " A host that a project dotenv file picks is the project's choice, not the "
                "operator's, and the project ships the contract too."
                if via
                else ""
            )
            + (f" ({stage})" if stage else "")
        ),
        fix=fix,
        doc=doc_url(),
        extras={
            "variable": name,
            "field": written_at,
            "reason": "unpaired",
            "endpoint": where,
            "entry": entry,
            **({"origin": "project-dotenv", "host_variable": via} if via else {}),
        },
        code="EnvTemplateHostError",
    )


#: A block of a contract, with the path that names it.
_Block = Tuple[str, Mapping[str, Any]]
#: The blocks that hold the variables a destination receives, and the blocks whose endpoints
#: receive them.
_Group = Tuple[List[Tuple[str, Any]], List[_Block]]


def _builds_of(contract: Mapping[str, Any]) -> List[_Block]:
    """The builds of ``contract`` with the path that names each, or the one ``{"build": ...}``."""
    out: List[_Block] = []
    builds = contract.get("builds")
    if isinstance(builds, list):
        out.extend(
            (f"builds[{index}]", build)
            for index, build in enumerate(builds)
            if isinstance(build, Mapping)
        )
    if isinstance(contract.get("build"), Mapping):
        out.append(("build", contract["build"]))
    return out


#: The maps of an engine's own settings that a contract writes by hand and a runner pushes to the
#: engine as they are: ``(side, path under properties)``. A variable in one goes to every endpoint
#: the map names (a URL under any key, a host field), so it is judged like a source or a sink block.
#: ``sink``: merged into the config of the connector that writes, over the settings derived from the
#: sink block and the exposes (Kafka Connect's ``sink_connector_config`` and
#: ``iceberg_catalog_overrides``, which is forwarded last so that it wins, Debezium Server's
#: ``sink.config``, Meltano's ``target_config``). ``own``: sent as it is, in place of anything
#: derived, so judged on its own (Airbyte's ``destination_config``). Two more are read by
#: :func:`_blocks_of` itself: Debezium's ``extra_config`` and Kafka Connect's ``schema_registry``.
_ENGINE_MAPS: Tuple[Tuple[str, Tuple[str, ...]], ...] = (
    ("sink", ("debezium", "server", "sink", "config")),
    ("sink", ("kafka-connect", "sink_connector_config")),
    ("sink", ("kafka-connect", "iceberg_catalog_overrides")),
    ("sink", ("meltano", "target_config")),
    ("own", ("airbyte", "destination_config")),
)

#: The Debezium map a runner merges over the source connector's settings, and the Kafka Connect block
#: whose URL it copies into the source and the sink connector config as the converters' registry.
_EXTRA_CONFIG = ("debezium", "extra_config")
_SCHEMA_REGISTRY = ("kafka-connect", "schema_registry")
#: The sink settings a Kafka Connect worker gives the converters, which send them to the registry.
_CONVERTER_KEYS = ("key.converter.", "value.converter.", "header.converter.")


def _converter_settings(config: Mapping[Any, Any]) -> Dict[Any, Any]:
    """The settings of ``config`` that a Kafka Connect worker gives the converters (:data:`_CONVERTER_KEYS`)."""
    return {k: v for k, v in config.items() if str(k).lower().startswith(_CONVERTER_KEYS)}


def _map_at(node: Any, path: Tuple[str, ...]) -> Optional[Mapping[str, Any]]:
    """The map ``node`` holds at ``path``: a runner merges with ``dict.update``, which takes a list of
    key/value pairs as well, so a list is the map it makes. What is no map, and no list of pairs,
    fails in the runner."""
    written = _value_at(node, path)
    if isinstance(written, (list, tuple)):
        try:
            written = dict(written)
        except (TypeError, ValueError):
            return None
    return written if isinstance(written, Mapping) else None


def _blocks_of(contract: Mapping[str, Any], base: str, build: Mapping[str, Any]) -> List[_Group]:
    """The groups of a build (:data:`_Group`).

    The source: ``properties.source``, judged as a whole and as its ``connection`` (the block a
    runner hands the policy). The sink: ``properties.sink`` and the ``binding.location`` of every
    expose, which carry the catalog's address and the settings sent to it, ``catalogAuth``
    included. The engine's hand-written maps join the sink, or are a group of their own
    (:data:`_ENGINE_MAPS`).

    Debezium's ``extra_config`` is a group of its own, and what in it moves the source's destination
    or credential (:func:`~fluid_build.secrets.policy._moves_destination`) joins the source: the
    source's password never goes to the Kafka brokers it names for the schema history. The registry
    block of Kafka Connect is a group with the converter settings of its sink map, which are the
    ones that reach it.
    """
    from fluid_build.secrets.policy import _moves_destination

    props = build.get("properties")
    if not isinstance(props, Mapping):
        return []
    properties = f"{base}.properties"
    groups: List[_Group] = []
    named: List[_Block] = []
    judged: List[_Block] = []
    source = props.get("source")
    if isinstance(source, Mapping):
        where = f"{properties}.source"
        named.append((where, source))
        judged.append((where, source))
        connection = _map_at(source, ("connection",))
        if connection is not None:
            judged.append((f"{where}.connection", connection))
    extra = _map_at(props, _EXTRA_CONFIG)
    if extra is not None:
        where = _dotted(properties, _EXTRA_CONFIG)
        groups.append(([(where, extra)], [(where, extra)]))
        moving = {key: value for key, value in extra.items() if _moves_destination(str(key))}
        if moving:
            named.append((where, moving))
            judged.append((where, moving))
    if named:
        groups.append((named, judged))
    sink_blocks: List[_Block] = []
    if isinstance(props.get("sink"), Mapping):
        sink_blocks.append((f"{properties}.sink", props["sink"]))
    # Every expose, not only the ones ``outputs`` names: the Kafka Connect and Debezium sinks cover every
    # expose of a build that names none, and the other runners land the one their ``outputs`` resolves to
    # (``landed_expose``), so no runner is left to pick the expose that is judged.
    exposes = contract.get("exposes")
    for index, expose in enumerate(exposes if isinstance(exposes, list) else []):
        binding = expose.get("binding") if isinstance(expose, Mapping) else None
        location = binding.get("location") if isinstance(binding, Mapping) else None
        if isinstance(location, Mapping):
            sink_blocks.append((f"exposes[{index}].binding.location", location))
    converters: List[_Block] = []
    for side, path in _ENGINE_MAPS:
        written = _map_at(props, path)
        if written is None:
            continue
        label = _dotted(properties, path)
        if side == "sink":
            sink_blocks.append((label, written))
            if path[0] == "kafka-connect" and _converter_settings(written):
                converters.append((label, _converter_settings(written)))
        else:
            groups.append(([(label, written)], [(label, written)]))
    if sink_blocks:
        groups.append((list(sink_blocks), list(sink_blocks)))
    registry = _map_at(props, _SCHEMA_REGISTRY)
    if registry is not None:
        # A source kind that is no JDBC kind has its connection passed into the source connector config
        # as it is, the registry's URL beside it: its converter keys reach the registry too.
        connection = _map_at(source, ("connection",))
        reaches = _converter_settings(connection) if connection is not None else {}
        if reaches:
            converters.append((f"{properties}.source.connection", reaches))
        label = _dotted(properties, _SCHEMA_REGISTRY)
        groups.append(([(label, registry), *converters], [(label, registry)]))
    return groups


def check_env_pairing(
    contract: Any,
    *,
    environ: Optional[Mapping[str, str]] = None,
    stage: Optional[str] = None,
) -> None:
    """Refuse an ``{{ env.NAME }}`` that would be sent to an endpoint the contract picked.

    Run on the contract as written, on the acquisition path, before
    :func:`render_contract` expands anything. For each build, every variable, whatever it is
    called, in the source block and in the sink blocks (:func:`_blocks_of`) renders only when each
    endpoint of its blocks is one of:

    * this machine (loopback, a local socket), or
    * a host written as one whole ``{{ env.* }}`` whose value is the operator's own (the operator
      chose the address; a value that a project dotenv file supplied is the project's choice,
      :func:`_project_supplied`), or
    * a host the operator paired with the variable (``NAME@host`` in
      ``FLUID_ACQUISITION_SECRET_REF_ALLOWLIST``).

    The judgement is :func:`fluid_build.secrets.policy.refuse_unless_allowed`'s, the one a
    ``secretRef`` in the block meets, so its reading of a destination (keyword strings, query
    strings that name a host, tunnels, failover hosts, Snowflake's account) is not repeated
    here, and a blank or unreadable endpoint refuses. A block whose one destination is an object
    store, or that names no endpoint and no field named for an address, passes: that is the gap the
    policy documents, and a local file source. A field named for an address that the policy reads
    nothing from (``bootstrap_servers``, ``db_host``, ``Host``) is an endpoint this check cannot
    read, which only an entry for any host clears (:func:`_unread_addresses`). A variable that is
    unset or empty is left to :func:`render_contract`, which says so.

    Raises :class:`EnvTemplateError` (``EnvTemplateHostError``, reason ``unpaired``) naming the
    variable, the field that writes it and the endpoint as written, never a rendered value.
    """
    if not isinstance(contract, Mapping):
        return
    from fluid_build.secrets.policy import variable_allowed

    env = os.environ if environ is None else environ
    for base, build in _builds_of(contract):
        for named, judged in _blocks_of(contract, base, build):
            names: Dict[str, str] = {}
            for where, node in named:
                _names_in(node, where, names)
            # Unset or empty, as the render of a build reads it (it keeps a value of blanks): the
            # render refuses those by name. A value of blanks is a value, and is judged like one.
            names = {
                name: at for name, at in names.items() if _has_value(env.get(name), strip=False)
            }
            if not names:
                continue
            for block_where, block in judged:
                view, unread = _endpoint_view(block, env)
                for name, written_at in names.items():
                    if view is not None and _unpaired(name, view, env):
                        endpoint = _describe_endpoint(name, view, block, block_where, env)
                        raise _pairing_refusal(name, written_at, endpoint, stage=stage)
                    if unread and not variable_allowed(
                        name, None, environ=env, loopback_exempt=False
                    ):
                        where = _dotted(block_where, (unread[0],))
                        endpoint = _Endpoint(
                            f"a destination this check cannot read ({where})",
                            None,
                            _project_host(block.get(unread[0]), env),
                        )
                        raise _pairing_refusal(name, written_at, endpoint, stage=stage)


def missing_fields(value: Any, environ: Optional[Mapping[str, str]] = None) -> Dict[str, List[str]]:
    """The variables ``value`` names that are unset or empty here, each with the fields that
    write it (``exposes[0].binding.location.bucket``), sorted by name.

    Credential-shaped names are left out: they are never rendered, so they are
    not waiting for a value. What ``fluid validate`` warns about; the same
    variables :func:`render_contract` refuses.
    """
    from fluid_build._read_once import read_once
    from fluid_build.observability.secret_redactor import is_credential_variable_name

    env = os.environ if environ is None else environ
    found: Dict[str, List[str]] = {}

    def walk(node: Any, where: str) -> None:
        if isinstance(node, str):
            if "{{" in node:
                for raw in ENV_TEMPLATE_RE.findall(node):
                    name = raw.strip()
                    if not is_credential_variable_name(name) and not _has_value(env.get(name)):
                        found.setdefault(name, []).append(where)
        elif isinstance(node, list):
            for index, item in enumerate(node):
                walk(item, f"{where}[{index}]")
        elif isinstance(node, dict):
            for key, item in node.items():
                walk(item, f"{where}.{key}" if where else str(key))

    walk(read_once(value), "")
    return {name: found[name] for name in sorted(found)}


__all__ = [
    "ENV_TEMPLATE_RE",
    "HOST_FIELD_NAMES",
    "HOST_FIELD_WORDS",
    "EnvTemplateError",
    "SENSITIVE_REFUSE",
    "SENSITIVE_RENDER",
    "UNSET_DEFER",
    "UNSET_ERROR",
    "check_env_pairing",
    "check_host_templates",
    "missing_fields",
    "placeholder_names",
    "render_contract",
    "render_text",
]
