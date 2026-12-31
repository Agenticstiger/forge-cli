# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""OdcsProvider — thin orchestrator over the :mod:`mappers` pipeline."""

from __future__ import annotations

import copy
import logging
import os
from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple, Union

from fluid_build.providers._export_safety import carried_extensions, carried_passthrough
from fluid_build.providers.base import ApplyResult, BaseProvider, ProviderError
from fluid_build.util.contract import contract_id_collision, expose_contract_id

from .io import read_input, write_output
from .mappers import EXPORT_PIPELINE, IMPORT_PIPELINE, normalize
from .mappers.base import PASSTHROUGH_KEY, ExportCtx, ImportCtx
from .validation import load_schema, roundtrip_check, validate, validate_via_vowl
from .versions import normalize_version, version_of


class OdcsProvider(BaseProvider):
    """ODCS bidirectional provider: v3.1.0 by default, v3.2.0 when asked.

    The version an export writes is the provider's ``odcs_version`` (``version=``
    here, or per call to :meth:`render`); nothing is written in another version
    unless the caller says so (see :mod:`.versions`).

    Public surface:
      - :meth:`render`            — FLUID → ODCS (one expose or whole contract)
      - :meth:`render_all_ports`  — one ODCS per FLUID expose
      - :meth:`import_contract`   — ODCS → FLUID (lossless when paired with export)
      - :meth:`validate_contract` — JSON Schema check
      - :meth:`roundtrip_check`   — diff helper for round-trip tests

    All real work lives in :mod:`fluid_build.providers.odcs.mappers`.
    """

    def __init__(self, version: Optional[str] = None) -> None:
        super().__init__()
        self.logger = logging.getLogger(f"{__name__}.{self.__class__.__name__}")
        self.odcs_version = normalize_version(version)
        self.odcs_spec_url = "https://github.com/bitol-io/open-data-contract-standard"
        self.schema = load_schema(self.odcs_version)
        self.include_quality_checks = os.getenv("ODCS_INCLUDE_QUALITY", "true").lower() == "true"
        self.include_sla = os.getenv("ODCS_INCLUDE_SLA", "true").lower() == "true"
        # Whether ``render()`` runs vowl's parser as a second-pass validator
        # on the emitted ODCS. Off by default so the vowl dependency stays
        # opt-in; flipped on by ``BitolOdpsProvider`` when ``strict_validation``
        # is set so the per-port ODCS contracts go through vowl too.
        self._vowl_validate_on_export = os.getenv("ODCS_VOWL_VALIDATE", "false").lower() == "true"

    @property
    def name(self) -> str:
        return "odcs"

    def capabilities(self) -> Mapping[str, bool]:
        caps = dict(super().capabilities())
        caps.update(
            {
                "planning": False,
                "apply": False,
                "render": True,
                "validate": True,
                "import": True,
                "supports_batch": False,
            }
        )
        return caps

    # ---- unsupported lifecycle hooks ------------------------------------

    def plan(self, contract: Mapping[str, Any]) -> List[Dict[str, Any]]:
        raise ProviderError(
            "ODCS provider does not support plan(). Use render() for export or "
            "import_contract() for ODCS → FLUID."
        )

    def apply(self, actions: Iterable[Mapping[str, Any]]) -> ApplyResult:
        raise ProviderError(
            "ODCS provider does not support apply(). Use render() for export or "
            "import_contract() for ODCS → FLUID."
        )

    # ---- export ---------------------------------------------------------

    def render(
        self,
        src: Union[Mapping[str, Any], Sequence[Mapping[str, Any]]],
        *,
        out: Optional[Union[Path, str]] = None,
        fmt: Optional[str] = "yaml",
        expose_id: Optional[str] = None,
        version: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Render a FLUID contract to ODCS (``version``, else the provider's ``odcs_version``).

        When ``expose_id`` is provided the rendered ODCS takes its ``id`` from
        :func:`fluid_build.util.contract.expose_contract_id` — the id that
        expose pins (``contract.id``), the one an ODPS import recorded for it,
        else the derived ``{product_id}.{expose_id}`` — and reads ``status``
        from that expose's lifecycle. That is exactly what the Bitol ODPS
        provider needs when emitting per-port contracts, and because the
        resolution reads the whole contract rather than the expose alone, this
        method answers the same id however it was reached.
        """
        if isinstance(src, list):
            raise ProviderError(
                "ODCS export does not support batch processing. "
                "Each contract should be exported separately."
            )

        # What an import parked in ``extensions`` is reduced first: the export moves some of it
        # into the contract's own keys, where the buckets below no longer hold it.
        src = carried_extensions(src, where="ODCS export (imported fields)")
        # Push any ``extensions.odcs`` round-trip state back into the inline
        # buckets the mappers read. No-op for hand-written FLUID contracts.
        src = normalize.rehydrate(src)
        # What an import parked on the contract is written back as it was, minus any credential.
        src = carried_passthrough(src, PASSTHROUGH_KEY, where="ODCS export (imported fields)")
        if expose_id:
            # Every per-expose ODCS in the tree is rendered here — this method
            # and ``render_all_ports``, which loops over it — so this is the
            # one place a contract-id collision has to be refused for all of
            # them. It was refused in ``BitolOdpsProvider.render`` only, and
            # the ODCS doors (``fluid generate standard --format odcs``,
            # ``fluid generate artifacts --emit odcs``) happily wrote two
            # documents carrying one ``id``: whichever of the two a consumer
            # resolves is arbitrary, and in the one-file-per-id layout the
            # second overwrites the first. Refusing rather than warning,
            # because serving one of two schemas under an id is worse than an
            # export that did not happen. The check runs before the scope, so
            # it sees the sibling the id collides with.
            collision = contract_id_collision(src)
            if collision:
                raise ProviderError(collision)
        fluid = self._scope_to_expose(src, expose_id) if expose_id else src
        odcs: Dict[str, Any] = {}
        odcs_version = normalize_version(version) if version is not None else self.odcs_version
        schema = self.schema if odcs_version == self.odcs_version else load_schema(odcs_version)
        ctx = ExportCtx(
            fluid=fluid,
            odcs=odcs,
            logger=self.logger,
            options={
                "odcs_version": odcs_version,
                "include_sla": self.include_sla,
                "include_quality_checks": self.include_quality_checks,
                "expose_id": expose_id,
                # The rules about valid data read linked exposes, which the scope drops.
                "whole_contract": src,
            },
        )
        for mapper in EXPORT_PIPELINE:
            mapper.to_odcs(ctx)

        # Default-on schema validation against the vendored ODCS JSON Schema of
        # the version being written. Warns rather than raises so a payload with
        # unmodeled extras still emits; callers opt into hard fail via
        # ODCS_VALIDATE_STRICT=true or by calling validate_contract() directly.
        if schema and os.getenv("ODCS_VALIDATE", "true").lower() == "true":
            try:
                validate(odcs, schema)
            except ProviderError as exc:
                if os.getenv("ODCS_VALIDATE_STRICT", "false").lower() == "true":
                    raise
                self.logger.warning("ODCS validation: %s", exc)

        # Second-pass validation through ``vowl`` (optional). Off by default
        # so the dependency is opt-in; flip ``ODCS_VOWL_VALIDATE=true`` (or
        # pass ``strict_validation=True`` callers that compose providers like
        # ``BitolOdpsProvider``) to run vowl's parser on the way out.
        if (
            self._vowl_validate_on_export
            or os.getenv("ODCS_VOWL_VALIDATE", "false").lower() == "true"
        ):
            diag = validate_via_vowl(odcs)
            if diag is not None and "skipped" in diag:
                self.logger.info("vowl: skipped, %s", diag["skipped"])
            elif diag is not None:
                self.logger.info(
                    "vowl: ODCS v%s parsed; %d checks across %d schema(s)",
                    diag["api_version"],
                    diag["total_checks"],
                    len(diag["schemas"]),
                )

        if out is not None and out != "-":
            write_output(odcs, out, fmt or "yaml")
            self.logger.info("Exported ODCS contract: %s", out)
        return odcs

    def render_all_ports(
        self,
        fluid: Mapping[str, Any],
        *,
        out_dir: Optional[Union[Path, str]] = None,
        fmt: Optional[str] = "yaml",
    ) -> List[Tuple[str, Dict[str, Any]]]:
        """One ODCS contract per FLUID expose. Files named ``product.odcs.<exposeId>.<fmt>``.

        ``exposeId`` is document-controlled and ``fluid generate artifacts``
        does not gate on ``fluid validate``, so a foreign contract could
        carry ``../../..`` here and escape ``out_dir`` (``write_output``
        does ``mkdir(parents=True)`` on the target's parent, materialising
        the chain). Every stem now goes through the shared
        :mod:`~fluid_build.providers._path_safety` gate; a schema-valid
        exposeId is unchanged, so the canonical filenames are preserved.
        """
        from fluid_build.providers._path_safety import safe_output_name

        results: List[Tuple[str, Dict[str, Any]]] = []
        for expose in fluid.get("exposes", []) or []:
            if not isinstance(expose, Mapping):
                continue
            eid = expose.get("exposeId") or expose.get("id")
            if not eid:
                self.logger.warning("Expose missing exposeId — skipping")
                continue
            out_path = None
            if out_dir is not None:
                out_path = safe_output_name(
                    out_dir, f"product.odcs.{eid}", f".{fmt}", fallback="product.odcs"
                )
            results.append((eid, self.render(fluid, out=out_path, fmt=fmt, expose_id=eid)))
        return results

    # ---- import ---------------------------------------------------------

    def import_contract(
        self,
        odcs: Union[Mapping[str, Any], str, Path],
        *,
        fallback_version: Optional[str] = None,
    ) -> Dict[str, Any]:
        odcs_data = read_input(odcs) if isinstance(odcs, (str, Path)) else dict(odcs)
        if self._schema_for(odcs_data):
            try:
                self.validate_contract(odcs_data)
            except ProviderError:
                # Validation failures during import are non-fatal — log and
                # continue so partially-malformed contracts can still be
                # inspected. We deliberately do NOT interpolate the
                # exception text: jsonschema includes offending field
                # values in its messages, and when ``odcs`` came from a
                # remote fetch via ContractResolver, that text would leak
                # response-body fragments into WARNING logs. Strict-mode
                # callers should call validate_contract themselves first
                # to surface the detail safely.
                self.logger.warning(
                    "ODCS import validation warning (call validate_contract "
                    "for details — message omitted to avoid leaking remote "
                    "response bodies into logs)"
                )

        fluid: Dict[str, Any] = {}
        ctx = ImportCtx(odcs=odcs_data, fluid=fluid, logger=self.logger)
        for mapper in IMPORT_PIPELINE:
            mapper.to_fluid(ctx)
        # The mappers write an intermediate shape; ``to_document`` turns it into
        # a document ``fluid validate`` accepts, parking the round-trip
        # pass-through in the schema's one open bucket (``extensions.odcs``).
        return normalize.to_document(fluid, odcs_data, fallback_version=fallback_version)

    # ---- validation / round-trip ---------------------------------------

    def validate_contract(self, odcs: Mapping[str, Any]) -> None:
        """Validate an ODCS contract payload against the vendored JSON Schema.

        The schema is the one of the version the payload declares in ``apiVersion``,
        else the provider's own (``self.schema``: v3.1.0 unless the provider was
        made for another version, or the caller replaced it).
        """
        schema = self._schema_for(odcs)
        if not schema:
            self.logger.warning("ODCS schema not available, skipping validation")
            return
        validate(odcs, schema)

    def _schema_for(self, odcs: Mapping[str, Any]) -> Optional[Dict[str, Any]]:
        """The schema ``odcs`` is held to: its declared version's, else ``self.schema``."""
        declared = version_of(odcs)
        if declared is None or declared == self.odcs_version:
            return self.schema
        return load_schema(declared)

    def roundtrip_check(self, odcs: Mapping[str, Any]) -> Dict[str, Any]:
        """Convert ODCS → FLUID → ODCS and return a structured diff.

        Returns ``{"equal": bool, "missing": [...], "extra": [...],
        "changed": [...]}``. Pure; no I/O.
        """
        fluid = self.import_contract(odcs)
        # At the version the document declares, so ``apiVersion`` and the servers a
        # newer version has are not reported as lost.
        reconstructed = self.render(fluid, version=version_of(odcs) or self.odcs_version)
        return roundtrip_check(odcs, reconstructed)

    # ---- internal helpers ----------------------------------------------

    def _scope_to_expose(self, fluid: Mapping[str, Any], expose_id: str) -> Dict[str, Any]:
        """Filter a FLUID contract to a single output port for per-port export."""
        scoped = copy.deepcopy(dict(fluid))
        exposes = [
            e
            for e in scoped.get("exposes", [])
            if isinstance(e, dict) and (e.get("exposeId") == expose_id or e.get("id") == expose_id)
        ]
        if not exposes:
            available = [
                e.get("exposeId") or e.get("id")
                for e in fluid.get("exposes", [])
                if isinstance(e, dict)
            ]
            raise ProviderError(
                f"Expose '{expose_id}' not found in contract. " f"Available exposeIds: {available}"
            )
        scoped["exposes"] = exposes
        # The id a port names for itself wins over the derived one, verbatim: a
        # derived id changes the moment the product or the expose is renamed,
        # which renames the contract under every consumer that references it,
        # and a catalog whose ids are its own (a UUID, say) could not be served
        # at all. The ODPS output port's ``contractId`` resolves through the
        # same helper, so the two stay the one string Bitol fragments mode
        # requires them to be. The *whole* contract goes in, not just the
        # expose: an ODPS import leaves the imported id in root
        # ``extensions.odps`` and only ``BitolOdpsProvider.render`` pushes it
        # down onto the expose first, so resolving from the expose alone made
        # every other entry point that renders a per-expose ODCS directly
        # (``render_all_ports``, the two Data Mesh Manager publish flows, the
        # copilot round-trip check, the catalog payload builder) re-derive an
        # id the source document had already named.
        scoped_id = expose_contract_id(fluid, exposes[0], expose_id=expose_id)
        if scoped_id:
            scoped["_scoped_id"] = scoped_id
        # The per-port contract is that port's contract, so it carries the port's
        # version (the ODPS output port's ``version`` is the same field) ahead of the
        # contract's own version, which shows only for a port that states none.
        # Otherwise a breaking change to a port would go out under the version it broke.
        expose_version = exposes[0].get("version")
        if expose_version not in (None, ""):
            scoped["_scoped_version"] = str(expose_version)
        # Only stamp a scoped status when the port actually declares one —
        # defaulting to "active" here used to mask the contract-root
        # ``lifecycle.state``, so every per-port export claimed "active".
        lifecycle = exposes[0].get("lifecycle") or {}
        if lifecycle.get("state"):
            scoped["_scoped_status"] = lifecycle["state"]
        return scoped
