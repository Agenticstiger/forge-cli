# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Validate-time gate for the governance a cloud binding cannot apply.

``fluid generate iac`` and ``fluid apply`` (and the state check of ``fluid diff``,
which emits the same module) refuse a principal that is unmapped or a placeholder, a
column restriction, mask or row filter nothing on the binding enforces, a Cloud KMS
key on AWS or an AWS key on GCP, retention or encryption on a GCP target that is not
a BigQuery table, and a Lake Formation tag the module cannot create or associate as
declared (a definition with no values, two definitions that are one resource, a
value the contract's definition of the tag does not allow, tags on a binding with no
Glue table), and Lake Formation on an Iceberg table that lives in a catalog other
than Glue; ``fluid plan`` does not run the emitter. This runs the SAME derivations
(``iac/providers/gcp_governance.py``, ``lf_governance`` and ``lf_tag_associations``
in ``iac/providers/aws.py``, ``iac/column_access.py``, ``iac/principals.py``) so
``fluid validate`` reports each refusal at stage 2, with the same message, instead of
at apply. The same shape as ``validate_gcp_binding``.
"""

from __future__ import annotations

from typing import Any, Dict, List, Mapping, Optional, Tuple

from ..providers._iceberg_catalog import binding_catalog_kind, is_glue_cataloged
from ..util.excerpt import excerpt
from .access import grants_covering, normalize_access_grants
from .base import UnsupportedBindingError
from .governance_notes import row_level_policy_refusals
from .principals import gcp_grants, principal_map
from .provider_match import binds_cloud, is_cloud


def _message(exc: UnsupportedBindingError) -> str:
    remedy = " ".join(exc.remediation)
    return f"{exc} {remedy}".strip()


def _lf_grants(binding: Mapping[str, Any]) -> List[Any]:
    governance = binding.get("governance") if isinstance(binding, Mapping) else None
    lake = governance.get("lakeFormation") if isinstance(governance, Mapping) else None
    grants = lake.get("grants") if isinstance(lake, Mapping) else None
    return list(grants) if isinstance(grants, list) else []


def _lf_tag_definition_errors(contract: Mapping[str, Any]) -> List[str]:
    """The refusal of the contract's account-level Lake Formation block (``admins``,
    then the LF-tag definitions), which the AWS emitter handles once for the whole
    contract; none for a contract with no expose bound to AWS."""
    from .providers.aws import lf_tag_definitions, refuse_lake_formation_admins

    for exposure in contract.get("exposes") or []:
        binding = exposure.get("binding") if isinstance(exposure, Mapping) else None
        if isinstance(binding, Mapping) and is_cloud(binding, "aws"):
            try:
                refuse_lake_formation_admins(contract)
                lf_tag_definitions(contract)
            except UnsupportedBindingError as exc:
                return [_message(exc)]
            break
    return []


def _lf_shared_place_errors(contract: Mapping[str, Any]) -> List[str]:
    """The refusal of two exposes on one Glue table, and of two names that fold to one key,
    where Lake Formation governance is involved, which the AWS emitter raises once for the
    whole contract."""
    from .providers.aws import refuse_shared_lake_formation_places

    try:
        refuse_shared_lake_formation_places(contract)
    except UnsupportedBindingError as exc:
        return [_message(exc)]
    return []


def _shared_address_errors(contract: Mapping[str, Any]) -> List[str]:
    """Two objects of the contract that would share an OpenTofu address, which the emitters of
    ``shared_addresses.CLOUDS`` refuse. A packaging block that cannot be read has its own finding.
    """
    from .packaging import PackagingError
    from .shared_addresses import CLOUDS, shared_address_refusals

    try:
        return [
            _message(refusal)
            for cloud in CLOUDS
            for refusal in shared_address_refusals(contract, cloud)
        ]
    except PackagingError:
        return []


def _lf_bucket_policy_errors(contract: Mapping[str, Any]) -> List[str]:
    """The refusal of a bucket policy that would let a restricted reader read the files, and of
    two exposes that ask one bucket for two kinds, which the AWS emitter raises for the whole
    contract."""
    from .providers.aws import refuse_bucket_policies

    try:
        refuse_bucket_policies(contract)
    except UnsupportedBindingError as exc:
        return [_message(exc)]
    except ValueError:
        return []  # ``packaging`` cannot be resolved (yet): its own check says so
    return []


def aws_plan_errors(contract: Mapping[str, Any]) -> List[str]:
    """The AWS planner's ops the OpenTofu engine does not create yet
    (``refuse_unemitted_ops``), from the planner itself, so ``fluid validate`` refuses
    what ``fluid plan`` and ``fluid apply`` refuse. The planner runs offline with a
    placeholder account.

    Apart from :func:`validate_governance`, and not caught here: a planner that stops on
    an error has checked nothing, so ``fluid validate`` reports that this check did not
    run, and the governance findings beside it stand. The whole of ``AwsProvider.plan``
    runs for that, since ``generate iac`` and ``apply`` stop on an error anywhere in it."""
    import logging

    from .._errors import AwsScheduleRunsNoBuildError
    from ..providers._iceberg_catalog import UnknownIcebergCatalogError
    from ..providers._plan_validation import PlannerFailedError
    from ..providers.aws.plan.planner import plan_actions
    from ..providers.aws.provider import AwsProvider
    from ..providers.base import ProviderError
    from .providers.aws import refuse_unemitted_ops

    if not binds_cloud(contract, "aws"):
        return []
    # A logger of its own, outside the logging tree and disabled: the planner logs
    # as it plans (planning_completed, glue_iam_binding_skipped), which is `fluid
    # plan`'s output, not validate's. Not getLogger(): a named logger is the
    # manager's to configure, and the CLI's logging setup re-enables propagation.
    quiet = logging.Logger(f"{__name__}.offline_plan")
    quiet.disabled = True
    try:
        actions = plan_actions(contract, "000000000000", "us-east-1", quiet)
    except UnknownIcebergCatalogError:  # iceberg_validation reports it, with the field
        return []
    try:
        refuse_unemitted_ops(actions)
    except UnsupportedBindingError as exc:
        return [_message(exc)]
    # Without ``sovereignty``: fluid validate checks it itself, against every region the
    # contract names, and a refusal here would hide an error further on.
    planned = {key: value for key, value in contract.items() if key != "sovereignty"}
    try:
        AwsProvider(account_id="000000000000", region="us-east-1", logger=quiet).plan(planned)
    except PlannerFailedError as exc:
        raise (exc.__cause__ or exc) from None
    except (ProviderError, AwsScheduleRunsNoBuildError):
        pass  # the provider's own refusals are fluid plan's to report
    return []


def check_planner(contract: Mapping[str, Any], cloud: str) -> None:
    """Run the planner of ``cloud`` (``gcp`` or ``snowflake``) on ``contract``, offline and with a
    placeholder account, and let its error out: ``generate iac`` and ``apply`` stop on it, so
    ``fluid validate`` says so before. AWS has :func:`aws_plan_errors`.

    Planned as those commands plan it, with its placeholders filled in. A variable that is unset
    here is ``fluid validate``'s own warning: the contract is planned with a word and with a
    number in its place, and only an error that both give is one of the contract."""
    import logging
    import os

    from ..util.env_templates import missing_fields, render_contract

    if not binds_cloud(contract, cloud):
        return
    quiet = logging.Logger(f"{__name__}.offline_plan")
    quiet.disabled = True
    unset = missing_fields(contract)
    for stand_in in ("placeholder", "1") if unset else ("",):
        environ = {**os.environ, **dict.fromkeys(unset, stand_in)}
        try:
            filled = render_contract(contract, environ=environ, logger=quiet)
            return _run_planner(filled, cloud, quiet)
        except Exception as exc:  # noqa: BLE001 - raised below, unless the other one plans
            error = exc
    raise error


def _run_planner(contract: Mapping[str, Any], cloud: str, quiet: Any) -> None:
    if cloud == "gcp":
        from ..providers.gcp.plan.planner import plan_actions as plan_gcp

        plan_gcp(contract, "placeholder-project", "us-central1", quiet)
    else:
        from ..providers.snowflake.plan.planner import plan_actions as plan_snowflake

        plan_snowflake(contract, "placeholder", None, "PLACEHOLDER", "PLACEHOLDER", quiet)


def _aws_refusal(
    contract: Mapping[str, Any], exposure: Mapping[str, Any], binding: Mapping[str, Any], index: int
) -> str:
    """What the AWS emitter refuses this expose with, or ``""``: Lake Formation on
    a table outside Glue, ``lf_governance``, then ``lf_tag_associations``, in the
    emitter's order.

    A name the masked view's SQL cannot quote raises a plain ``ValueError``
    (``validate_ident``), on which the emitter stops too. It is reported here as the
    expose's error: escaping, it would end :func:`validate_governance`, and
    ``fluid validate`` would report no governance finding at all.
    """
    from ..providers._iceberg_catalog import FAMILY_UNKNOWN, catalog_kind_info, is_iceberg_format
    from .providers.aws import (
        lf_governance,
        lf_tag_associations,
        refuse_lake_formation_on_external_catalog,
    )

    if (
        is_iceberg_format(binding.get("format"))
        and catalog_kind_info(binding_catalog_kind(binding)).family == FAMILY_UNKNOWN
    ):
        # The unknown catalog value is the error (iceberg_validation reports
        # it, and apply refuses it before any governance): a Lake Formation,
        # column or row refusal naming the typo as a catalog is noise.
        return ""
    try:
        # Lake Formation on an Iceberg table another catalog owns would
        # otherwise be dropped at apply: refused first, as the emitter does.
        refuse_lake_formation_on_external_catalog(exposure, binding, index)
        lf_governance(exposure, binding, index)
        lf_tag_associations(contract, exposure, binding, index)
    except UnsupportedBindingError as exc:
        return _message(exc)
    except ValueError as exc:
        return f"exposes[{exposure.get('exposeId') or index}]: {exc}"
    return ""


def _aws_open_restrictions(
    contract: Mapping[str, Any], exposure: Mapping[str, Any], binding: Mapping[str, Any], index: int
) -> List[str]:
    """Warnings for an expose the emitter does not refuse: a restriction on files that are not
    registered with Lake Formation, and principals of an identity provider that one person can
    come in as, one of them restricted and the other not."""
    from .column_access import lf_shared_readers
    from .providers.aws import lf_registration_findings, lf_shared_rows

    try:
        return [
            *lf_registration_findings(contract, exposure, binding, index)[0],
            *lf_shared_readers(exposure, binding, index),
            *lf_shared_rows(exposure, binding, index)[0],
        ]
    except (UnsupportedBindingError, ValueError):
        return []  # what the emitter does not get to: another check reports it


def _grant_placement_errors(contract: Mapping[str, Any]) -> List[str]:
    """What the GCP emitter refuses about where a grant may be placed, in one pass: a scope
    it cannot read, conditions it does not write, a bucket or a table resource that a
    grant names only some of the exposes of, and limits a grant would read past."""
    from .providers import gcp as _gcp

    errors: List[str] = []
    for refuse in (
        _gcp.refuse_unmapped_grant_scopes,
        _gcp.refuse_conditional_grants,
        _gcp.refuse_shared_bucket_grants,
        _gcp.refuse_shared_table_grants,
        _gcp.refuse_bypassed_limits,
    ):
        try:
            refuse(contract, validating=True)
        except UnsupportedBindingError as exc:
            errors.append(_message(exc))
    return errors


def _access_gap(
    contract: Mapping[str, Any], exposure: Mapping[str, Any], binding: Mapping[str, Any], index: int
) -> Optional[Tuple[str, str]]:
    """``("glue", id)``, ``("redshift", id)`` or ``("elsewhere", "id (catalog)")`` for an aws
    binding that declares no Lake Formation grants, the one place the contract's access intent
    has nothing to write it."""
    from .providers.aws_redshift import keeps_table

    if _lf_grants(binding):
        return None
    expose_id = excerpt(str(exposure.get("exposeId") or index))
    if keeps_table(contract, exposure):
        return "redshift", expose_id
    if is_glue_cataloged(binding):
        return "glue", expose_id
    return "elsewhere", f"{expose_id} ({excerpt(str(binding_catalog_kind(binding)))})"


def _access_warnings(grants: Any, gaps: Mapping[str, List[str]]) -> List[str]:
    """What ``accessPolicy.grants`` the AWS emitter does not write are reported as. ``gaps``: the
    exposes by where their table is (:func:`_access_gap`)."""
    unenforced, elsewhere = gaps.get("glue"), gaps.get("elsewhere")
    in_redshift = gaps.get("redshift")
    warnings: List[str] = []
    if grants and unenforced:
        # Only here is the contract's access intent unenforced on AWS: a binding
        # with Lake Formation grants is how the aws overlay says who reads, and
        # warning for it too failed `fluid validate --strict` for every contract
        # that carries accessPolicy for its gcp deployment.
        warnings.append(
            f"accessPolicy.grants are not enforced on aws binding(s) {', '.join(unenforced)}: "
            "the AWS emitter does not write accessPolicy, and these bindings declare no "
            "governance.lakeFormation.grants, the AWS form of who may read the table. Add "
            "them to the aws overlay's binding (column restrictions then narrow them)."
        )
    if grants and elsewhere:
        warnings.append(
            f"accessPolicy.grants are not enforced on aws binding(s) {', '.join(elsewhere)}: "
            "their Iceberg tables live in a catalog other than Glue, and the AWS emitter "
            "writes access only as Lake Formation grants on a Glue table. Grant access in "
            "that catalog."
        )
    if grants and in_redshift:
        warnings.append(
            f"accessPolicy.grants are not enforced on aws binding(s) {', '.join(in_redshift)}: "
            "Redshift Serverless keeps their tables, and the AWS emitter writes access only as "
            "Lake Formation grants on a Glue table. Grant access in Redshift."
        )
    return warnings


def aws_access_warnings(contract: Mapping[str, Any]) -> List[str]:
    """The ``accessPolicy.grants`` warnings of :func:`validate_governance`, alone, for the
    commands that print them and refuse nothing (``fluid plan``, ``fluid apply``)."""
    grants = normalize_access_grants(contract)
    gaps: Dict[str, List[str]] = {}
    shared: List[str] = []
    for index, exposure in enumerate(contract.get("exposes") or []):
        binding = exposure.get("binding") if isinstance(exposure, Mapping) else None
        if isinstance(binding, Mapping) and is_cloud(binding, "aws"):
            # An expose the emitter refuses is reported as that refusal, not as an access gap.
            gap = (
                None
                if _aws_refusal(contract, exposure, binding, index)
                else _access_gap(contract, exposure, binding, index)
            )
            if gap is not None:
                gaps.setdefault(gap[0], []).append(gap[1])
            # Again with every template resolved, which ``fluid validate`` could not judge.
            shared.extend(_aws_open_restrictions(contract, exposure, binding, index))
    return [*_access_warnings(grants, gaps), *shared]


def validate_governance(contract: Mapping[str, Any]) -> Tuple[List[str], List[str]]:
    """``(errors, warnings)`` for the contract's cloud bindings.

    Each binding is dispatched on its platform first: an ``aws`` binding is checked
    against what the AWS emitter writes.
    """
    from .providers import gcp as _gcp
    from .providers import gcp_governance as _gov
    from .providers.aws import validate_aws_column_types
    from .providers.snowflake import validate_snowflake_column_types, validate_snowflake_governance

    errors: List[str] = []
    warnings: List[str] = []
    # Column types a Glue table cannot hold: refused by the emitter, written as
    # ``string`` with a warning here, or exact.
    type_errors, type_warnings = validate_aws_column_types(contract)
    errors.extend(type_errors)
    warnings.extend(type_warnings)
    # Snowflake column types the emitter refuses (a decimal a NUMBER cannot take, a type an
    # Iceberg table has no column for), and the Iceberg columns not written as declared.
    type_errors, type_warnings = validate_snowflake_column_types(contract)
    errors.extend(type_errors)
    warnings.extend(type_warnings)
    # Grants, column masks and row filters Snowflake cannot express, and what nothing applies
    # there (a customer-managed key, declared masking): refused by the emitter.
    governance_errors, governance_warnings = validate_snowflake_governance(contract)
    errors.extend(governance_errors)
    warnings.extend(governance_warnings)
    # Labels that meet one tag name, a value or a count a Snowflake tag cannot hold: refused
    # by the emitter too.
    from ..util.prose_masking import mask_prose, own_secrets
    from .providers.snowflake_tags import validate_snowflake_tags

    tag_errors, tag_warnings = validate_snowflake_tags(contract)
    # A tag error names the label's key, and a key can hold a credential too.
    own = own_secrets(contract)
    errors.extend(mask_prose(error, own) for error in tag_errors)
    warnings.extend(tag_warnings)
    # Two columns the module would write under one name (``loan_id`` and ``LOAN_ID``): refused
    # by the emitter too.
    from .providers.snowflake_columns import validate_snowflake_columns

    # A label or a tag that holds a credential, refused by every emitter; one in a description is
    # masked where it is published.
    from .published_texts import label_refusals, masked_fields, text_warning

    errors.extend(_message(refusal) for refusal in label_refusals(contract))
    warnings.extend(text_warning(where) for where in masked_fields(contract))
    column_errors, column_warnings = validate_snowflake_columns(contract)
    errors.extend(column_errors)
    warnings.extend(column_warnings)
    grants = normalize_access_grants(contract)
    # AWS tables in another catalog or in Redshift: Lake Formation cannot reach them,
    # so the remedy the warning for a Glue table gives would itself be refused or useless.
    gaps: Dict[str, List[str]] = {}
    for refuse in (_gov.refuse_mixed_dataset_encryption, _gov.refuse_shared_policy_tags):
        try:
            refuse(contract)
        except UnsupportedBindingError as exc:
            errors.append(_message(exc))
    errors.extend(_grant_placement_errors(contract))
    warnings.extend(_gcp.view_grant_warnings(contract))
    errors.extend(_lf_tag_definition_errors(contract))
    errors.extend(_lf_shared_place_errors(contract))
    errors.extend(_shared_address_errors(contract))
    for index, exposure in enumerate(contract.get("exposes") or []):
        if not isinstance(exposure, Mapping):
            continue
        binding = exposure.get("binding") or {}
        if not isinstance(binding, Mapping):
            continue
        try:
            principal_map(binding)
            if is_cloud(binding, "aws"):
                refusal = _aws_refusal(contract, exposure, binding, index)
                gap = None if refusal else _access_gap(contract, exposure, binding, index)
                if refusal:
                    errors.append(refusal)
                    continue
                warnings.extend(_aws_open_restrictions(contract, exposure, binding, index))
                if gap is not None:
                    gaps.setdefault(gap[0], []).append(gap[1])
                continue
            if not _gov.gcp_owned(binding):
                continue
            target = _gcp.resolve_gcp_target(binding)
            if target in (_gcp.BIGQUERY_TABLE, _gcp.BIGQUERY_VIEW):
                _gov.validate_bigquery_governance(
                    contract, exposure, index, is_view=(target == _gcp.BIGQUERY_VIEW)
                )
            elif target is not None:
                _gov.refuse_unsupported_target(exposure, index, target)
                if target in (_gcp.GCS_BUCKET, _gcp.ICEBERG_STORAGE):
                    covering = grants_covering(grants, exposure)
                    gcp_grants(covering, binding, where=f"exposes[{index}] accessPolicy")
        except UnsupportedBindingError as exc:
            errors.append(_message(exc))
    if not errors:  # the emitter gets to the bucket policy last
        errors.extend(_lf_bucket_policy_errors(contract))
    for _index, refusal in row_level_policy_refusals(contract):
        errors.append(_message(refusal))
    warnings.extend(_access_warnings(grants, gaps))
    return errors, warnings


__all__ = ["aws_access_warnings", "aws_plan_errors", "check_planner", "validate_governance"]
