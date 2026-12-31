# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Typed error catalog for user-facing errors (tier-0 shared leaf).

Every error is a class with five fields:

  - ``what``  — one-line summary of what happened
  - ``where`` — file:line:col when applicable, else None
  - ``why``   — underlying cause
  - ``fix``   — concrete remediation
  - ``doc``   — stable doc URL

Rendered via ``rich`` for TTY output; emitted as a stable JSON shape under
``--json`` so tooling (CI, IDEs) can act on the same fields without scraping
text. No raw stack traces in user-facing output unless ``--debug`` is set.

This module is a **tier-0 shared leaf** — stdlib-only (``rich`` is imported
lazily inside :meth:`FluidUserError.render`), with no ``fluid_build.*``
upstreams. It lives at the bottom of the import graph so both ``cli`` and
``build_runners`` (and ``forge`` and the providers) can import the runtime
error catalog without inducing the ``build_runners → cli`` edge that the
``[tool.importlinter]`` contracts forbid. The public home for these names
used to be ``fluid_build.cli._errors``; that module is now a backwards-compat
re-export shim so external imports stay stable.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any, Dict, Optional

# The docs site root. Re-exported by ``_error_catalog`` as ``DOC_BASE``, listed
# in two ``__all__``s, and asserted as a URL prefix by four tests — a static
# analyser that reads this module alone will report it unused; it is not.
_DOC_BASE = "https://agenticstiger.github.io/forge_docs"

# Topic -> a route the docs site ACTUALLY SERVES.
#
# What this replaces was `f"{base}/{topic}"`, and both halves were wrong. The
# base was `forge.fluid.dev`, which does not resolve — so all 54 catalogued
# events and all 15 typed errors below printed a link to nothing. And composing
# the path from a topic word manufactured a plausible URL whether or not anyone
# had written that page, which is why swapping the host alone would only have
# traded a dead domain for 404s: eleven of the sixteen topics had no page.
#
# `test_docs_urls_are_well_formed_under_doc_base` passed throughout, because
# "well formed" meant "starts with the base the function had just prefixed".
# Composition is what made a missing page indistinguishable from a real one, so
# the fix is a map: a topic with no entry goes to the troubleshooting page
# rather than to a URL invented from its own name.
_DOC_ROUTES = {
    # dedicated pages, where one exists
    "capabilities": "advanced/capability-warnings.html",
    "cost": "advanced/cost-tracking.html",
    "installation": "getting-started/",
    "providers": "cli/providers.html",
    "secrets": "cli/secrets.html",  # pragma: allowlist secret
    "sovereignty": "concepts/sovereignty.html",
    "sovereignty#residency": "concepts/sovereignty.html",
    "supply-chain": "cli/verify-signature.html",
    # otherwise the reference page that documents these fifteen errors by name,
    # anchored to the section the error is listed under
    "acquisition": "advanced/typed-cli-errors.html#validation-schema",
    "schema-evolution": "advanced/typed-cli-errors.html#validation-schema",
    "installation#extras": "advanced/typed-cli-errors.html#capability-negotiation",
    "troubleshooting#connectivity": "advanced/typed-cli-errors.html#connectivity-secrets",
    "concurrency": "advanced/typed-cli-errors.html#pipeline-operations",
    "dlq": "advanced/typed-cli-errors.html#pipeline-operations",
    "replay": "advanced/typed-cli-errors.html#pipeline-operations",
    "infra#drift": "advanced/typed-cli-errors.html#governance",
    # the safety gate's own section, which shows its message and remediation
    "iceberg-catalog-move": "cli/apply.html#iceberg-catalog-move-guard",
    # the command's own Errors section
    "policy-compile#errors": "cli/policy-compile.html#errors",
    # the command whose findings carry these codes (``fluid validate``'s issues[])
    "validate": "cli/validate.html",
}
_DOC_FALLBACK = "advanced/production-troubleshooting.html"


def doc_url(topic: Optional[str] = None) -> str:
    """Absolute docs URL for ``topic``; the troubleshooting page when unmapped.

    Never composes a path out of an unknown topic: an unmapped topic is a page
    nobody has written, and guessing its URL is how a link rots invisibly.
    """
    return f"{_DOC_BASE}/{_DOC_ROUTES.get(topic or '', _DOC_FALLBACK)}"


#: The longest panel title :meth:`FluidUserError.render` keeps on the border: the panel is
#: 100 columns wide, less its corners and padding.
_TITLE_MAX = 90


def spell(value: Any, indent: Optional[str] = None) -> str:
    """``value`` as text with each character that is not printable spelled as ``repr`` writes
    it, never cut: the form of an error field that goes to a terminal, a log line or a
    message another error carries.

    Text with nothing to spell is returned as given, byte for byte, and so is text whose only
    such characters are line breaks (without ``indent``: see :func:`_shown`). Anything else is
    redacted first, in the strict mode log records use, and then spelled line by line: a spelled
    ``\\x1b`` ends in a word character and would hide the key of ``password=...`` (or a short
    registered value) from a redactor that reads the text afterwards. ``\\r\\n`` becomes one
    line break, after the redactor has read the text, and a lone ``\\r`` is spelled.
    Function-local imports: this module is a stdlib-only leaf, and the redactor is read only
    when there is something to spell.

    With ``indent``, a printer that writes a label in front of the text passes the margin the
    text sits at: every line after a line break that holds text starts with it, so contract
    text cannot start a line at the margin and pose as the next label. The text is then masked
    with the redactor the console uses, even when there is nothing to spell (see :func:`_shown`).
    """
    if indent is not None:
        return _shown(value, indent)
    text = str(value)
    if text.isprintable() or text.replace("\r\n", "").replace("\n", "").isprintable():
        return text
    return _spell_lines(text)


def _spell_lines(text: str) -> str:
    """``text``, which holds a character to spell, redacted and then spelled one line at a
    time (a line break stays a line break, and ``\\r\\n`` becomes one after the redactor)."""
    from .observability.secret_redactor import redact_secret_text
    from .util.excerpt import spelled

    redacted = redact_secret_text(text)
    if "\r\n" in redacted:
        # A value registered with ``\r\n`` in it matched above. One registered with ``\n`` only
        # matches once the pairs are one break, so the text is read a second time.
        redacted = redact_secret_text(redacted.replace("\r\n", "\n"))
    return "\n".join(spelled(line) for line in redacted.split("\n"))


def _shown(value: Any, indent: str) -> str:
    """``value`` as a renderer shows it: :func:`spell`, with a line break kept and every line
    after it started with ``indent``.

    A field quotes contract text (an expose id, a region), and ``fluid generate iac`` runs
    no schema check, so the text may hold an escape sequence, a bidi control or a line
    break. A line break stays one (a cause chain is written on two lines) and every line
    after it starts with ``indent``, so the text cannot start a line at the margin or pose as
    the next label. Blank lines are dropped, so a field cannot start or end in an empty line, or
    set a block apart.

    Text that holds a line break or a character to spell is redacted first, in the strict mode
    log records use, and only then given its margin: a secret that spans a line break (a key
    in PEM form) or a key and its value on two lines would not match once the margin sat
    between them. Printable text on one line, which is nearly all of it, is masked with the
    redactor the console uses (a registered value shorter than 6 characters is left alone),
    here and not in the finished text: a panel wraps a long field over rows and pads each
    row, so a value or a key and its value would not read as one thing.
    """
    raw = str(value)
    plain = raw.replace("\r\n", "\n")
    if plain.isprintable():
        from .observability.secret_redactor import redact_secret_text

        return redact_secret_text(plain, short_values=False)
    lines = [line for line in _spell_lines(raw).split("\n") if line.strip()]
    first, *rest = lines or [""]
    return "\n".join([first, *(f"{indent}{line}" for line in rest)])


@dataclass
class FluidUserError(Exception):
    """Base class for typed user-facing errors. Emit via ``render`` / ``as_json``."""

    what: str
    why: str
    fix: str
    doc: str
    where: Optional[str] = None
    code: str = "FluidUserError"
    extras: Dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        super().__init__(self.what)

    def __str__(self) -> str:
        """The ``what``, spelled (see :func:`spell`); the fields and ``args[0]`` stay raw."""
        return spell(self.what)

    def as_json(self) -> str:
        """The error as a JSON document: ``code``, ``what``, ``where``, ``why``, ``fix``, ``doc``
        and ``extras``, every string in it masked with the redactor the console uses (the values
        the process holds as secrets, and ``key=value`` shapes), ``extras`` however deep they
        nest, and the keys of its mappings too. The error keeps its raw fields."""
        from .observability.secret_redactor import redact_secret_text, redact_value

        def keyed(value: Any) -> Any:
            """``value`` with the text of each key of a mapping masked as its values are."""
            if isinstance(value, dict):
                return {
                    (redact_secret_text(k, short_values=False) if isinstance(k, str) else k): keyed(
                        v
                    )
                    for k, v in value.items()
                }
            if isinstance(value, (list, tuple)):
                return [keyed(item) for item in value]
            return value

        document = {
            "code": self.code,
            "what": self.what,
            "where": self.where,
            "why": self.why,
            "fix": self.fix,
            "doc": self.doc,
            "extras": self.extras,
        }
        return json.dumps(keyed(redact_value(document, short_values=False)), sort_keys=True)

    def render(self, *, color: bool = True) -> str:
        """Render to a string suitable for human consumption.

        ``rich`` is used when available; otherwise plain text. The renderer
        intentionally avoids any cross-cutting state — it returns a string so
        the caller can route it to stderr, a logger, or a buffer. Each field is masked with the
        redactor the console uses before it is laid out (see :func:`_shown`), so a caller that
        writes the text as it is needs no redaction of its own.
        """
        try:
            from rich.console import Console
            from rich.panel import Panel
            from rich.text import Text
        except Exception:
            return self._render_plain()

        from io import StringIO

        buf = StringIO()
        console = Console(file=buf, force_terminal=color, no_color=not color, width=100)
        body = Text()
        # Every field as :func:`_shown` spells it, a line after a line break indented under
        # the five columns of the labels.
        what = _shown(self.what, "     ")
        title = f"✗ {what}"
        if len(title) > _TITLE_MAX or "\n" in what:
            # A panel title is cut at the border, not wrapped: a long ``what`` (a refusal that
            # lists every finding) goes in the body, whole, and the title names the error.
            body.append(f"{what}\n", style="bold")
            title = f"✗ {_shown(self.code, '')}"
        if self.where:
            body.append("in   ", style="dim")
            body.append(f"{_shown(self.where, '     ')}\n")
        body.append("why  ", style="dim")
        body.append(f"{_shown(self.why, '     ')}\n")
        body.append("fix  ", style="dim")
        body.append(f"{_shown(self.fix, '     ')}\n")
        body.append("doc  ", style="dim")
        body.append(f"{_shown(self.doc, '     ')}")
        # The title as ``Text``, never a string: Rich reads a string title as markup, so a
        # ``what`` quoting ``[link=...]`` wrote a terminal hyperlink and ``[/]`` raised.
        console.print(Panel(body, title=Text(title), border_style="red"))
        return buf.getvalue()

    def detail(self) -> str:
        """``what`` with its ``why``, ``fix`` and ``code``, as the text of a result or a log line.

        ``str()`` of the error is the ``what`` alone, so a place that reports ``str(error)`` loses
        the remedy; callers redact what this returns like any other output text.
        """
        lines = [_shown(self.what, "    ")]
        if self.where:
            lines.append(f"  in: {_shown(self.where, '    ')}")
        for label, value in (("why", self.why), ("fix", self.fix), ("code", self.code)):
            if value:
                lines.append(f"  {label}: {_shown(value, '    ')}")
        return "\n".join(lines)

    def _render_plain(self) -> str:
        indent = " " * 7  # under the value, past "  why  "
        out = [f"✗ {_shown(self.what, indent)}"]
        if self.where:
            out.append(f"  in   {_shown(self.where, indent)}")
        out.append(f"  why  {_shown(self.why, indent)}")
        out.append(f"  fix  {_shown(self.fix, indent)}")
        out.append(f"  doc  {_shown(self.doc, indent)}")
        return "\n".join(out)


def user_error_text(exc: BaseException) -> str:
    """What to show of ``exc``: ``str(exc)``, or for a typed user error its :meth:`detail`."""
    return exc.detail() if isinstance(exc, FluidUserError) else str(exc)


# ── Concrete error classes ──────────────────────────────────────────────


@dataclass
class SchemaValidationError(FluidUserError):
    code: str = "SchemaValidationError"

    @classmethod
    def for_field(
        cls,
        *,
        contract_path: str,
        line: Optional[int],
        col: Optional[int],
        field_path: str,
        message: str,
    ) -> "SchemaValidationError":
        where = contract_path
        if line is not None:
            where += f":{line}"
            if col is not None:
                where += f":{col}"
        return cls(
            what=f"{field_path}: {message}",
            where=where,
            why=f"The contract field {field_path} did not satisfy the v0.7.3 schema.",
            fix=f"Adjust {field_path} to match the schema. Run `fluid validate <contract>` for the full error list.",
            doc=doc_url("acquisition"),
        )


@dataclass
class CapabilityMismatchError(FluidUserError):
    code: str = "CapabilityMismatchError"

    @classmethod
    def for_runner(
        cls,
        *,
        runner_name: str,
        asked: list[str],
        declared: list[str],
        suggestion: Optional[str] = None,
    ) -> "CapabilityMismatchError":
        missing = sorted(set(asked) - set(declared))
        return cls(
            what=f"runner `{runner_name}` does not support capability {missing}",
            why=(
                f"build asks for capabilities={sorted(asked)}; runner declares {sorted(declared)}."
            ),
            fix=(
                suggestion
                or f"Switch engine to one declaring {missing}, or remove from build.capabilities."
            ),
            doc=doc_url("capabilities"),
        )


@dataclass
class SecretResolutionError(FluidUserError):
    code: str = "SecretResolutionError"

    @classmethod
    def for_ref(
        cls, *, ref: str, reason: str, fix: Optional[str] = None
    ) -> "SecretResolutionError":
        return cls(
            what=f"failed to resolve secret `{ref}`",
            why=reason,
            fix=fix or "Configure the secret backend (vault, aws, gcp, azure, env) and retry.",
            doc=doc_url("secrets"),
        )


@dataclass
class SovereigntyViolationError(FluidUserError):
    code: str = "SovereigntyViolationError"

    @classmethod
    def for_connector(cls, *, connector: str, jurisdiction: str) -> "SovereigntyViolationError":
        return cls(
            what=f"connector `{connector}` is not allowed in jurisdiction {jurisdiction}",
            why=(
                f"contract.sovereignty.jurisdiction = {jurisdiction!r}; connector is not on the "
                f"allow-list."
            ),
            fix=(
                f"Use a connector image approved for {jurisdiction}, or update sovereignty.jurisdiction."
            ),
            doc=doc_url("sovereignty"),
        )


@dataclass
class ConnectivityProbeError(FluidUserError):
    code: str = "ConnectivityProbeError"

    @classmethod
    def for_target(cls, *, target: str, reason: str) -> "ConnectivityProbeError":
        return cls(
            what=f"connectivity probe failed: {target}",
            why=reason,
            fix="Check VPN / network policy / credentials. Run `fluid doctor --scope ingestion`.",
            doc=doc_url("troubleshooting#connectivity"),
        )


@dataclass
class PartialFailureError(FluidUserError):
    code: str = "PartialFailureError"

    @classmethod
    def for_streams(
        cls,
        *,
        succeeded: list[str],
        failed: list[str],
        status_command: str = "fluid runs status <product>",
    ) -> "PartialFailureError":
        return cls(
            what="partial success: some streams failed",
            why=f"succeeded={succeeded}; failed={failed}.",
            fix=(
                f"Read why each stream failed: `{status_command}` shows the error of each "
                "stream. Repair it and run the build again."
            ),
            doc=doc_url("replay"),
        )


@dataclass
class DLQOverflowError(FluidUserError):
    code: str = "DLQOverflowError"

    @classmethod
    def for_run(
        cls,
        *,
        count: int,
        cap: int,
        alerts: list[str],
        folder: str = "",
        command: str = "fluid runs logs <product> --component dlq",
        cap_setting: str = "maxRecordsBeforeAbort",
    ) -> "DLQOverflowError":
        """``folder`` holds the rejected records and ``command`` prints them: empty when the
        records are where ``fluid runs logs`` does not read. ``cap_setting`` names the field
        that raises ``cap``: empty where the build has none."""
        where = f"The rejected records are in {folder}, one .ndjson file for each stream. "
        read = f"Read them with `{command}`, repair" if command else "Read them, repair"
        raising = f" or raise {cap_setting}" if cap_setting else ""
        return cls(
            what="DLQ overflow",
            why=f"{count} records exceeded maxRecordsBeforeAbort={cap}; alerts={alerts}.",
            fix=(
                f"{where if folder else ''}{read} them at the source{raising}, and run the "
                "build again."
            ),
            doc=doc_url("dlq"),
        )


@dataclass
class SchemaDriftError(FluidUserError):
    code: str = "SchemaDriftError"

    @classmethod
    def for_diff(
        cls, *, baseline_digest: str, current_digest: str, summary: str
    ) -> "SchemaDriftError":
        return cls(
            what="source schema drift detected",
            why=f"baseline={baseline_digest} current={current_digest}; {summary}",
            fix=(
                "Review contract.exposes[].contract.schemaPolicy; if policy=evolve_safe, this is "
                "expected. If strict/discover_and_freeze, update the contract or fix the source."
            ),
            doc=doc_url("schema-evolution"),
        )


@dataclass
class BudgetExceededError(FluidUserError):
    code: str = "BudgetExceededError"

    @classmethod
    def for_cap(cls, *, dimension: str, used: int, cap: int) -> "BudgetExceededError":
        return cls(
            what=f"monthly budget exceeded: {dimension}",
            why=f"used={used}, cap={cap}.",
            fix=(
                "Raise properties.cost.budget.monthly cap, or set onExceed=warn to allow runs to "
                "proceed with an alert."
            ),
            doc=doc_url("cost"),
        )


@dataclass
class LockHeldError(FluidUserError):
    code: str = "LockHeldError"

    @classmethod
    def for_resource(cls, *, holder: str, scope: str, resource_id: str) -> "LockHeldError":
        return cls(
            what=f"lock held: {scope}:{resource_id}",
            why=f"another run (holder={holder}) holds the single-flight lock.",
            fix=(
                "Wait for the holder to finish, change concurrency.lock.onContended to 'queue', or "
                "release manually if the holder is gone."
            ),
            doc=doc_url("concurrency"),
        )


@dataclass
class StaleReplayError(FluidUserError):
    code: str = "StaleReplayError"

    @classmethod
    def for_run(cls, *, run_id: str, retention_horizon: str) -> "StaleReplayError":
        return cls(
            what=f"replay target {run_id} is past retention horizon",
            why=f"retention.runState={retention_horizon} elapsed; manifest no longer available.",
            fix="Pick a more recent run, or extend retention.runState.",
            doc=doc_url("replay"),
        )


@dataclass
class MissingExtraError(FluidUserError):
    code: str = "MissingExtraError"

    @classmethod
    def for_extra(cls, *, extra: str, install_hint: str) -> "MissingExtraError":
        return cls(
            what=f"optional extra '{extra}' is not installed",
            why=f"the requested engine requires the '{extra}' extra; it isn't on the import path.",
            fix=install_hint,
            doc=doc_url("installation#extras"),
        )


@dataclass
class InfraDriftError(FluidUserError):
    code: str = "InfraDriftError"

    @classmethod
    def for_chart(cls, *, chart: str, declared: str, live: str) -> "InfraDriftError":
        return cls(
            what=f"infrastructure drift: {chart}",
            why=f"declared chart version={declared}; live cluster version={live}.",
            fix="Run `fluid plan <contract>` and review the Infrastructure section, then `fluid apply`.",
            doc=doc_url("infra#drift"),
        )


@dataclass
class ResidencyViolationError(FluidUserError):
    code: str = "ResidencyViolationError"

    @classmethod
    def for_transfer(
        cls, *, from_region: str, to_region: str, jurisdiction: str
    ) -> "ResidencyViolationError":
        return cls(
            what=f"data residency violation: {from_region} → {to_region}",
            why=(
                f"sovereignty.allowedRegions or sovereignty.deniedRegions keeps the data out of "
                f"{from_region} (allowed: {jurisdiction})."
            ),
            fix=(
                "Use an allowed region, or update sovereignty.allowedRegions and "
                "sovereignty.deniedRegions once compliance has approved the change."
            ),
            doc=doc_url("sovereignty#residency"),
        )


@dataclass
class SupplyChainViolationError(FluidUserError):
    code: str = "SupplyChainViolationError"

    @classmethod
    def for_image(cls, *, image_ref: str, reason: str) -> "SupplyChainViolationError":
        return cls(
            what=f"image signature verification failed: {image_ref}",
            why=reason,
            fix=(
                "Pin a Cosign-signed image with the configured public key, or update "
                "sovereignty.allowedSigners."
            ),
            doc=doc_url("supply-chain"),
        )


@dataclass
class AwsScheduleRunsNoBuildError(FluidUserError):
    """The contract asks AWS to run the product on a schedule or event, and forge cannot.

    Nothing forge deploys on AWS runs a product's builds, so a schedule or a trigger
    aimed at AWS would fire and do nothing. ``fluid plan``, ``fluid generate iac`` and
    ``fluid apply`` share the one planner refusal, so all three show this text.
    """

    code: str = "AwsScheduleRunsNoBuildError"

    @classmethod
    def for_orchestration(
        cls, *, findings: "list[str]", engine: Optional[str]
    ) -> "AwsScheduleRunsNoBuildError":
        from fluid_build.util.excerpt import excerpt

        # Contract text: a control character in it is spelled, never sent to the terminal.
        shown = excerpt(engine) if engine else "unset"
        asked = list(findings)
        if not any(finding.startswith("orchestration.engine:") for finding in asked):
            asked.append(f"orchestration.engine: {shown}")
        fixes = []
        if any(not finding.startswith("orchestration.triggers") for finding in findings):
            fixes.append(
                "Run the product from a scheduler that runs it: set orchestration.engine to "
                "dagster or prefect and have it run `fluid apply --mode amend-and-build` on that "
                "cadence, or run the same command from CI. For Airflow, "
                "`fluid generate schedule --scheduler airflow` writes a DAG for an Airflow you "
                "run; on AWS, apply the contract without orchestration.schedule (see "
                "mwaa-environment-not-emitted)."
            )
        if "orchestration.triggers" in findings:
            fixes.append(
                "Remove orchestration.triggers, which nothing forge deploys or generates acts "
                "on, and run `fluid apply --mode amend-and-build` from CI or your scheduler "
                "when the event happens."
            )
        return cls(
            what=(
                "The contract asks AWS to run this product on a schedule or event "
                f"({'; '.join(asked)}), and forge deploys nothing on AWS that runs a "
                "product's builds."
            ),
            why=(
                "A generated AWS schedule would fire and run no build, so a green apply "
                "would stand for a pipeline that does nothing."
            ),
            fix=" ".join(fixes),
            doc=doc_url(),
            where="orchestration",
            extras={"engine": shown, "findings": list(findings)},
        )
