# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Authoring lint: what an unedited template, or a guess, leaves in a contract.

``fluid validate`` runs these rules after its other contract rules. Each flags a
value the schema accepts but no real contract ships:

* ``contract_placeholder_email``: a contact address (owner, steward, oncall,
  support: a key that names a way to reach someone) at a domain reserved for
  documentation (RFC 2606, RFC 6761: example.com, ``.test``, ``.invalid``), at a
  stand-in domain (company.com, yourcompany.com), or with a stand-in mailbox
  (test@, noreply@, owner@). The CLI cannot see the request, so it cannot tell an
  invented address from a real one; these are the shapes nobody reads.
* ``contract_template_residue``: a value only the starter template writes
  (``fluid forge --template starter``): ``starter-product``, ``starter_table``,
  ``SELECT 1 AS id``, the ``data-team`` owner (read at ``metadata.owner.team`` only:
  elsewhere it is an ordinary channel, tag or label). The agent eval grades the
  same strings (``tests/agent_evals/harness.py::TEMPLATE_RESIDUE``).
* ``contract_placeholder_value``: TODO, FIXME, TBD, CHANGEME, or a ``<...>``
  stand-in such as ``<your-team>``.
* ``contract_sdp_joins``: a build of an SDP (Bronze) product that joins. An SDP
  reads one source as it is (``forge/product_types.py``), so a join makes it an
  ADP (Silver): a rule that follows from the contract's own classification.
* ``contract_unrendered_build_step_ref``: an Airflow task's ``buildStepRef``
  (``orchestration.airflow.tasks[]``, also in task groups and in a build's own
  ``execution.orchestration``). It names a legacy ``transformations[]`` step, and
  no command runs one step: ``fluid generate schedule`` runs each build as one
  ``fluid apply --build-id`` task, in the order ``builds[].dependencies`` gives.

All are warnings: ``fluid validate`` passes and ``--strict`` fails. Every message
says what to write instead, for a person and for an agent, and never invites a
guess: the fix for an invented address is the real one, or none. The other
rule that follows from the classification, an SDP that consumes a product this
workspace cannot resolve, lives with the composition check in ``cli/validate.py``.

The rule shape follows Spectral's (a selector over the document, a check, a
message, a severity). Pure, and light (the standard library and the product
types): it reads the contract and returns findings; ``cli/validate.py`` records
them.
"""

from __future__ import annotations

import bisect
import re
from dataclasses import dataclass, replace
from typing import Any, FrozenSet, Iterator, List, Mapping, Optional, Tuple

from fluid_build._validation_issues import dotted, json_pointer
from fluid_build._validation_issues import nearest_key as _key

Path = Tuple[Any, ...]


@dataclass(frozen=True)
class LintFinding:
    """One authoring-lint finding, reported as a warning.

    ``message`` says what is wrong and ends with ``fix``, what to write instead, so
    the text output needs nothing else; ``--format json`` gives ``fix`` on its own.
    """

    event: str
    pointer: str
    message: str
    fix: str
    parts: Path = ()


def _finding(event: str, parts: Path, what: str, fix: str) -> LintFinding:
    return LintFinding(event, json_pointer(parts), f"{what} {fix}", fix, parts)


#: Blocks whose values the lint never reads or quotes: a ``catalogAuth`` field names an
#: environment variable, and a secret pasted in its place must not be printed
#: (``schema_manager._UNQUOTED_VALUE_PATHS``, which ``format_schema_error`` honours).
_UNREAD_KEYS = frozenset({"catalogAuth"})


def _strings(node: Any, parts: Path = ()) -> Iterator[Tuple[Path, str]]:
    """Every string value in ``node``, with the path to it, in document order."""
    if isinstance(node, Mapping):
        for key, value in node.items():
            if key not in _UNREAD_KEYS:
                yield from _strings(value, (*parts, key))
    elif isinstance(node, list):
        for index, value in enumerate(node):
            yield from _strings(value, (*parts, index))
    elif isinstance(node, str):
        yield parts, node


def _dotted(parts: Path) -> str:
    """``exposes[0].contract.schema[1].type``: a path as ``fluid validate`` prints one."""
    return dotted(parts) or "root"


# ── placeholder email ───────────────────────────────────────────────────────

#: An address standing on its own: at the start, or after white space or one of ``<("',;``.
#: So never a URI's userinfo (``user:password@host``), and never the tail of a longer token
#: (``password=secret@host``): a message quotes what it matches, and a fragment of a
#: credential would slip past the console's URL redaction.
_EMAIL = re.compile(
    r"(?:(?<![^\s<(\"',;])|(?<=mailto:))([A-Za-z0-9._+-]+)@([A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+)(?!\.?[\w@-])"
)
#: The words of a key that holds a way to reach someone: the contact emails this rule
#: is about. An access grant's principal is not one (the governance check owns those).
_CONTACT_WORDS = frozenset(
    """email emails mail contact contacts owner owners oncall maintainer maintainers steward
    stewards author authors dpo support alert alerts notification notifications notify
    escalation""".split()
)


def _is_contact_path(parts: Path) -> bool:
    """Whether a key on ``parts`` names a contact: ``ownerEmail``, ``on_call``, ``notifications``."""
    for part in parts:
        if not isinstance(part, str):
            continue
        words = [w.lower() for w in re.findall(r"[A-Z]?[a-z]+|[A-Z]+(?![a-z])|\d+", part)]
        joined = "".join(words)
        if _CONTACT_WORDS.intersection(words) or joined in _CONTACT_WORDS or "oncall" in joined:
            return True
    return False


#: RFC 2606 section 3: second-level names reserved for documentation, with any subdomain.
_RESERVED_DOMAINS = ("example.com", "example.net", "example.org")
#: RFC 2606 section 2 and RFC 6761: top-level names no mailbox is ever at.
_RESERVED_TLDS = frozenset({"example", "test", "invalid", "localhost"})
#: Registrable names that stand in for "your company" in templates and generated text.
_STAND_IN_NAMES = frozenset(
    {
        "company",
        "yourcompany",
        "your-company",
        "mycompany",
        "my-company",
        "yourdomain",
        "your-domain",
        "mydomain",
        "domain",
        "example",
        "test",
    }
)
#: Second-level labels under which a country code registers names (example.co.uk).
_REGISTRY_LABELS = frozenset({"co", "com", "org", "net", "ac", "gov", "edu"})
_NO_REPLY = frozenset({"noreply", "no-reply", "no_reply", "donotreply", "do-not-reply"})
#: Mailboxes that stand in for a person or a team.
_STAND_IN_MAILBOXES = frozenset(
    {
        "test",
        "tester",
        "testing",
        "owner",
        "user",
        "username",
        "someone",
        "somebody",
        "name",
        "yourname",
        "your.name",
        "your-name",
        "you",
        "me",
        "email",
        "firstname",
        "firstname.lastname",
        "first.last",
        "john.doe",
        "jane.doe",
        "johndoe",
        "janedoe",
        "foo",
        "bar",
        "foobar",
        "changeme",
        "placeholder",
        "dummy",
        "fake",
        "sample",
        "example",
    }
)


def _why_placeholder(local: str, domain: str) -> Optional[str]:
    """Why ``local@domain`` reaches nobody, or ``None`` when it may be real."""
    domain = domain.lower().rstrip(".")
    labels = domain.split(".")
    if labels[-1] in _RESERVED_TLDS or any(
        domain == d or domain.endswith("." + d) for d in _RESERVED_DOMAINS
    ):
        return f"{domain} is reserved for documentation (RFC 2606), so no mailbox is at it"
    registered = labels[-2]
    if registered in _REGISTRY_LABELS and len(labels) >= 3:
        registered = labels[-3]
    if registered in _STAND_IN_NAMES:
        return f"{domain} is a stand-in domain, not the product team's"
    mailbox = local.lower()
    if mailbox in _NO_REPLY:
        return "a no-reply address is not a contact: nobody reads it"
    if mailbox in _STAND_IN_MAILBOXES:
        return f"{local}@ is a stand-in mailbox, not a contact"
    return None


def _placeholder_emails(contract: Mapping[str, Any]) -> Iterator[LintFinding]:
    for parts, value in _strings(contract):
        if not _is_contact_path(parts) or "://" in value:
            continue  # not a contact field, or a URI (whose userinfo is no address)
        for match in _EMAIL.finditer(value):
            local, domain = match.group(1), match.group(2)
            if not domain.rsplit(".", 1)[-1].isalpha():
                continue  # an IP-shaped or numeric tail is no domain
            why = _why_placeholder(local, domain)
            if why is None:
                continue
            address = match.group(0)
            if value.strip() == address and _key(parts).lower().endswith("email"):
                fix = (
                    "Use the owning team's real address, never a guess; if there is none, "
                    "delete the key (it is optional)."
                )
            else:
                fix = "Replace it with a real address, never a guess, or remove it."
            yield _finding(
                "contract_placeholder_email",
                parts,
                f"{_dotted(parts)}: {address!r} is a placeholder address: {why}.",
                fix,
            )
            break  # one finding per value


# ── starter-template residue ────────────────────────────────────────────────

#: Text only an unedited starter template writes, matched case-insensitively and
#: with runs of white space read as one space.
_RESIDUE_TOKENS = (
    "starter-product",
    "starter_table",
    "select 1 as id",
    "starter data product",
    "minimal starter contract",
    "starter template",
)
#: Each token on its own, not as part of a longer name (``select 1 as identifier``).
_RESIDUE_TOKEN_RE = {t: rf"(?<![\w-]){re.escape(t)}(?![\w-])" for t in _RESIDUE_TOKENS}
#: Residue only as a whole value, and only at the exact path a starter writes it: a real team's
#: name may contain the word, and ``data-team`` is an ordinary channel, tag or label anywhere
#: else (``channel: data-team`` in an alert route's options). Every starter writes it as the
#: owner's team (``build_minimal_contract`` for ``--blank`` and guided mode, ``_v073_builder``
#: for ``--template``, ``fluid init``'s scan, the data-model emitter), so one path is enough:
#: the rule names fields, as Helm's ``required`` does, and does not scan every string.
_RESIDUE_VALUES: Mapping[Path, FrozenSet[str]] = {
    ("metadata", "owner", "team"): frozenset({"data-team"}),
}


def _residue_token(value: str, parts: Path = ()) -> Optional[str]:
    """The starter text ``value`` still holds, or ``None``. The long tokens match in any
    string; a value in :data:`_RESIDUE_VALUES` matches only at its path ``parts``."""
    text = re.sub(r"\s+", " ", value.strip().lower())
    if text in _RESIDUE_VALUES.get(parts, frozenset()):
        return text
    return next((t for t in _RESIDUE_TOKENS if re.search(_RESIDUE_TOKEN_RE[t], text)), None)


def _slug(text: str) -> str:
    """``text`` as an id part: lower case, any other run of characters one ``_``."""
    return re.sub(r"[^a-z0-9]+", "_", text.lower()).strip("_")


def _residue_fix(parts: Path, contract: Mapping[str, Any]) -> str:
    if parts == ("id",):
        domain, name = contract.get("domain"), contract.get("name")
        if isinstance(domain, str) and isinstance(name, str):
            if (
                _residue_token(domain, ("domain",)) is None
                and _residue_token(name, ("name",)) is None
            ):
                if _slug(domain) and _slug(name):
                    example = f"{_slug(domain)}.{_slug(name)}"
                    return f"Write the product's own id, <domain>.<name>: {example}."
        return "Write the product's own id, <domain>.<name>, for example sales.orders_raw."
    if "semantics" in parts:
        return "Delete exposes[].semantics unless the product needs a semantic model."
    if parts[:1] == ("builds",):
        return "Write the product's real build, or delete builds if it has none."
    if parts[:1] == ("exposes",):
        return "Name the output after what the product publishes: its exposeId, file or table."
    if _key(parts) in {"team", "owner"}:
        return "Write the owning team's real name, never a guess."
    if parts == ("name",):
        return "Write the product's name."
    if parts == ("description",):
        return "Describe this product."
    return "Replace it with the product's own value."


def _template_residue(contract: Mapping[str, Any]) -> Iterator[LintFinding]:
    reported_semantics = set()
    for parts, value in _strings(contract):
        token = _residue_token(value, parts)
        if token is None:
            continue
        if "semantics" in parts:
            # The starter's semantic model is one block: report it once, as a block.
            parts = parts[: parts.index("semantics") + 1]
            if parts in reported_semantics:
                continue
            reported_semantics.add(parts)
            message = f"{_dotted(parts)} is the starter template's semantic model ({token!r})."
        else:
            # The token, never the value: a value can be a whole connection string.
            message = f"{_dotted(parts)} still holds the starter template's {token!r}."
        yield _finding("contract_template_residue", parts, message, _residue_fix(parts, contract))


# ── placeholder values ──────────────────────────────────────────────────────

#: Conventional markers for work not done, upper case as they are written; the
#: lower-case words are left alone (a "todo" app is a real subject).
_MARKER = re.compile(r"\b(TODO|FIXME|TBD)\b")
_FILL_IN = re.compile(r"\b(change[_-]?me|replace[_-]?me|fill[_-]?me[_-]?in|lorem ipsum)\b", re.I)
#: ``<your-team>``, ``<domain>.<name>``; not ``array<string>`` (a type), ``<=`` or ``</b>``.
_ANGLE = re.compile(r"(?<![\w<])<([A-Za-z][A-Za-z0-9 _.:-]{0,60})>")
#: A markdown code span, which may run across a folded line.
_CODE_SPAN = re.compile(r"`[^`]*`")
#: HTML a description may carry, which is markup, not a stand-in.
_HTML_TAGS = frozenset(
    """a abbr address article aside b blockquote body br caption center cite code col
    colgroup dd del details dfn div dl dt em figcaption figure font footer h1 h2 h3 h4 h5
    h6 head header hr html i img ins kbd li main mark nav ol p pre q s samp section small
    span strike strong sub summary sup table tbody td tfoot th thead time tr tt u ul var
    wbr""".split()
)
#: Keys whose value is code (SQL, an expression, a regex): ``<`` there is an operator.
_CODE_KEYS = frozenset(
    {"sql", "query", "expr", "expression", "filter", "condition", "where", "predicate"}
    | {"code", "script", "command", "commands", "pattern", "regex", "selector", "template"}
)
#: Keys whose value is prose about a value: a description, a definition, a task's doc. There a
#: key template (``EDG-<site_id>-<yyyymmdd>``) says how a value is built; in any other value a
#: ``<...>`` joined to text is a gap in the value itself (``<your-bucket>-prod``).
_PROSE_KEYS = frozenset({"description", "businessDefinition", "doc", "docMd"})


def _placeholder(value: str, parts: Path) -> Optional[str]:
    if _key(parts) in _CODE_KEYS:
        # A literal is data ('TODO' as a status); a comment's TODO is not. Comments are
        # matched first, so an apostrophe in one ("-- it's a TODO") opens no literal.
        value = _SQL_NOISE.sub(lambda m: m.group(0) if m.group(0)[:1] in "-/" else "''", value)
    marker = _MARKER.search(value) or _FILL_IN.search(value)
    if marker:
        return marker.group(0)
    if _key(parts) in _CODE_KEYS:
        return None
    # In a `code span` a <...> is a command's metavariable (`fluid <verb> --env x`), not a gap.
    text = _CODE_SPAN.sub(" ", value)
    slots = [m for m in _ANGLE.finditer(text) if m.group(1).strip().lower() not in _HTML_TAGS]
    if not slots:
        return None
    if not any(part in _PROSE_KEYS for part in parts if isinstance(part, str)):
        return slots[0].group(0)
    templates = _key_template_spans(text)
    starts = [start for start, _ in templates]
    for match in slots:
        at = bisect.bisect_right(starts, match.start()) - 1
        if at < 0 or match.start() >= templates[at][1]:
            return match.group(0)
    return None


#: Any ``<...>`` that can stand in a key (``<GP|OC>``, ``<a or b>``), not only what ``_ANGLE`` reports.
_ANY_SLOT = re.compile(r"<[^<>\n]{1,60}>")
#: A word that is a key template once its slots are taken out: letters, digits and the joiners
#: ``-``, ``_`` and ``.``, with at least one letter or digit left (``EDG--``, ``S3_C``). A word that
#: keeps ``:``, ``/``, ``@``, ``=`` or other punctuation is an address or a path (``s3://<bucket>``).
_TEMPLATE_WORD = re.compile(r"(?=[A-Za-z0-9_.-]*[A-Za-z0-9])[A-Za-z0-9_.-]+")
#: Quotes, brackets and the marks that end a clause or a sentence: they sit around a word in
#: prose without being part of it.
_PROSE_EDGES = "\"'()[]{}*.,;:!?\u2018\u2019\u201c\u201d\u00ab\u00bb\u2026"


def _key_template_spans(text: str) -> "list[tuple[int, int]]":
    """The spans of the whitespace-separated words of *text* that are key templates.

    One pass over the string, so the cost is linear however many slots it holds. A slot may hold
    spaces (``<route_id or edge_id>``), so the slots are masked before the text is split, and the
    quotes, brackets and stops around a word are not part of it (``(EDG-<site_id>).``).
    """
    # The mask is NUL, so a NUL already in the text reads as a space and never as a slot.
    masked = _ANY_SLOT.sub(lambda m: "\0" * len(m.group(0)), text.replace("\0", " "))
    spans = []
    for word in re.finditer(r"\S+", masked):
        core = word.group(0).strip(_PROSE_EDGES)
        if "\0" in core and _TEMPLATE_WORD.fullmatch(core.replace("\0", "")):
            spans.append(word.span())
    return spans


def _placeholder_values(contract: Mapping[str, Any]) -> Iterator[LintFinding]:
    for parts, value in _strings(contract):
        found = _placeholder(value, parts)
        if found is None:
            continue
        yield _finding(
            "contract_placeholder_value",
            parts,
            f"{_dotted(parts)}: {found!r} is a placeholder, not a value.",
            "Write the real value, or delete the key when it is optional; when it is "
            "required and nothing gives it, say so rather than make one up.",
        )


# ── what the product's own classification rules out ────────────────────────

#: A join that only unpacks one row's nested values (``CROSS JOIN UNNEST``,
#: ``LATERAL FLATTEN``) reads one source; any other join combines sources.
_JOIN = re.compile(r"\bJOIN\b(?!\s+(?:LATERAL|UNNEST|TABLE|FLATTEN|EXPLODE)\b)", re.I)


#: A comment or a string literal, left to right in one pass; one left open runs to the
#: end, so an unterminated ``/*`` or ``'`` is read once, not once per later match.
_SQL_LITERAL = re.compile(r"'(?:[^'\\]|\\.|'')*(?:'|\Z)", re.S)
_SQL_NOISE = re.compile(r"--[^\n]*|/\*.*?(?:\*/|\Z)|" + _SQL_LITERAL.pattern, re.S)


def _sql_code(sql: str) -> str:
    """``sql`` without comments and string literals, which a keyword search must skip."""
    return _SQL_NOISE.sub(" ", sql)


def _sdp_joins(contract: Mapping[str, Any]) -> Iterator[LintFinding]:
    """An SDP (Bronze) copies one source as it is: a build that joins is an ADP's."""
    from fluid_build.forge.product_types import get_product_type

    metadata = contract.get("metadata")
    if not isinstance(metadata, Mapping):
        return
    declared = metadata.get("productType") or metadata.get("layer")
    product_type = get_product_type(str(declared)) if declared else None
    if product_type is None or product_type.code != "SDP":
        return
    builds = contract.get("builds")
    for index, build in enumerate(builds if isinstance(builds, list) else []):
        properties = build.get("properties") if isinstance(build, Mapping) else None
        sql = properties.get("sql") if isinstance(properties, Mapping) else None
        if not isinstance(sql, str) or not _JOIN.search(_sql_code(sql)):
            continue
        yield _finding(
            "contract_sdp_joins",
            ("builds", index, "properties", "sql"),
            f"builds[{index}].properties.sql: an SDP (Bronze) reads one source as it is, "
            "with no joins or business logic, but this build joins.",
            "If the product combines sources, set metadata.productType to ADP and "
            "metadata.layer to Silver; otherwise read the one source without the join.",
        )


def _step_refs(node: Any, parts: Path, under_orchestration: bool) -> Iterator[Path]:
    """The path of every ``buildStepRef`` an ``orchestration`` block holds, in document order."""
    if isinstance(node, Mapping):
        for key, value in node.items():
            if key == "buildStepRef" and under_orchestration and value not in (None, ""):
                yield (*parts, key)
            elif isinstance(value, (Mapping, list)):
                inside = under_orchestration or key == "orchestration"
                yield from _step_refs(value, (*parts, key), inside)
    elif isinstance(node, list):
        for index, value in enumerate(node):
            yield from _step_refs(value, (*parts, index), under_orchestration)


def _build_step_refs(contract: Mapping[str, Any]) -> Iterator[LintFinding]:
    """``buildStepRef`` on an Airflow task: the schema accepts it, and no DAG runs it."""
    for parts in _step_refs(contract, (), False):
        yield _finding(
            "contract_unrendered_build_step_ref",
            parts,
            f"{_dotted(parts)}: no generated DAG runs this. It names a transformations[] step, "
            "no command runs a single step, and fluid generate schedule runs each build as "
            "one fluid apply --build-id task.",
            "Remove buildStepRef. To run a build after another, list that one in its "
            "builds[].dependencies.",
        )


def lint_contract(contract: Any, locate: Optional[Any] = None) -> List[LintFinding]:
    """Every authoring-lint finding in ``contract``, rule by rule, in document order.

    ``locate`` (the loader's, as JSON-Schema errors get it) names the fragment file and
    line a value was written at: ``frag/owner.yaml:3 (metadata.owner.email): ...``.
    """
    if not isinstance(contract, Mapping):
        return []
    findings: List[LintFinding] = []
    for rule in (
        _placeholder_emails,
        _template_residue,
        _placeholder_values,
        _sdp_joins,
        _build_step_refs,
    ):
        findings.extend(rule(contract))
    return [_located(f, locate) for f in findings] if locate is not None else findings


def _located(finding: LintFinding, locate: Any) -> LintFinding:
    where = locate(list(finding.parts))
    dotted = _dotted(finding.parts)
    if not where or not finding.message.startswith(dotted):
        return finding
    return replace(finding, message=f"{where} ({dotted}){finding.message[len(dotted):]}")
