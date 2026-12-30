# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``fluid verify``: the live bucket policy lets no restricted reader read the table's files.

The ``restrictedFiles`` dimension of the S3 + Glue verifier, present only where the contract
withholds a column or a row from someone, or grants the table without a right to read it. An
``Allow`` in the bucket policy lets its principal read the objects past Lake Formation, so past
that restriction (``iac/providers/aws_lf_files.py``). An earlier forge wrote one for every
grantee of another account, and a policy can be written outside the contract.

``s3:GetBucketPolicy`` reads it. A caller that may not is told so: the status is ``warn``, and
never ``pass``. So is a statement that cannot be judged from its text (a condition, a wildcard
before the end of its resource, a ``Deny`` beside it other than for an encrypted connection,
``NotPrincipal``), and a principal that a column's allow list does not name. What the reader's own
account lets it do is not known here, and a statement for the whole account that owns the bucket
leaves it to just that: it is a note too.
"""

from __future__ import annotations

import fnmatch
import logging
from typing import Any, Callable, Dict, List, Mapping, Optional, Tuple

LOG = logging.getLogger("fluid.cli.verify.lf_files")

ClientFactory = Callable[[str, str], Any]

#: What reads an object, in lower case.
_READS = ("s3:getobject", "s3:getobjectversion")
#: Conditions on the connection, which every ordinary reader meets.
_TLS_KEYS = frozenset({"aws:securetransport", "s3:tlsversion"})


def _listed(value: Any) -> List[str]:
    return [str(one) for one in ([value] if isinstance(value, str) else value or [])]


def _principals(statement: Mapping[str, Any]) -> List[str]:
    principal = statement.get("Principal")
    if isinstance(principal, Mapping):
        return [*_listed(principal.get("AWS")), *_listed(principal.get("CanonicalUser"))]
    return _listed(principal)


def _known(principal: str) -> bool:
    """An ARN or an account id: not a canonical user, nor the id S3 shows for a deleted role."""
    return principal.startswith("arn:") or (len(principal) == 12 and principal.isdigit())


def _reads(statement: Mapping[str, Any]) -> bool:
    actions = [action.lower() for action in _listed(statement.get("Action"))]
    return "NotAction" in statement or any(
        fnmatch.fnmatchcase(read, one) for read in _READS for one in actions
    )


def _reaches(statement: Mapping[str, Any], bucket: str, path: str) -> Optional[bool]:
    """Whether a statement's resources reach the files of the table at ``bucket``/``path``.
    ``None`` where its text does not say: a wildcard before the end, or ``NotResource``."""
    from fluid_build.iac.providers.aws_lf_files import files_begin

    inside = f"{bucket}/{files_begin(path)}"
    found: Optional[bool] = None if "NotResource" in statement else False
    for resource in _listed(statement.get("Resource")):
        named = resource.split(":::", 1)[-1]
        fixed = named.split("*", 1)[0].split("?", 1)[0]
        if named == fixed:  # one object
            hit = named.startswith(inside) or named == f"{bucket}/{path}"
        else:
            hit = inside.startswith(fixed) or fixed.startswith(inside)
        if hit and named in (fixed, f"{fixed}*", f"{bucket}/{path}*"):
            return True
        if hit:
            found = None
    return found


def _stops(deny: Mapping[str, Any], bucket: str, path: str, principal: str) -> bool:
    """Whether a ``Deny`` may keep ``principal`` from these objects. One that asks for an
    encrypted connection alone keeps no reader out."""
    if deny.get("Effect") != "Deny" or not _reads(deny) or _reaches(deny, bucket, path) is False:
        return False
    asked = [
        str(name).lower()
        for keys in (deny.get("Condition") or {}).values()
        for name in (keys if isinstance(keys, Mapping) else ("unknown",))
    ]
    if asked and all(name in _TLS_KEYS for name in asked):
        return False
    from fluid_build.iac.principals import HOLDS, aws_principal_key, aws_principal_relation

    named = [one for one in _principals(deny) if one == "*" or _known(one)]
    return (
        "NotPrincipal" in deny
        or "*" in named
        or any(
            aws_principal_key(one) == aws_principal_key(principal)
            or aws_principal_relation(one, principal) == HOLDS
            for one in named
        )
    )


def _only_through_its_account(principal: str, identity: str) -> Optional[str]:
    """The account id, where ``principal`` is a whole account and ``identity`` one of those in it."""
    from fluid_build.iac.principals import aws_principal_account, aws_principal_key

    account = aws_principal_account(principal)
    whole = account is not None and aws_principal_key(principal) == account
    return account if whole and aws_principal_key(identity) != account else None


def _left_to_iam(account: str, identity: str, place: str, owns: Optional[bool]) -> str:
    """The note on a statement for a whole account that owns the bucket, or may own it. It hands
    the right to the account, whose IAM policies give it on, and in the bucket's own account those
    are enough without the statement:
    https://docs.aws.amazon.com/IAM/latest/UserGuide/access_policies.html#policies-syntax-examples
    """
    if owns:
        return (
            f"the bucket policy names the whole account {account}, which owns the bucket: whether "
            f"{identity} reads the objects under {place} straight from S3 is decided by its own "
            "IAM policies, which were not looked at"
        )
    return (
        f"the bucket policy lets the whole account {account} read the objects under {place} "
        "straight from S3, and whether that account owns the bucket could not be told: if it does "
        f"not, the statement opens them to {identity}, and if it does, the IAM policies of "
        f"{identity} decide, which were not looked at"
    )


def _judged(
    statements: List[Mapping[str, Any]],
    files: Any,
    owns_bucket: Callable[[str], Optional[bool]],
) -> Tuple[List[str], List[str]]:
    """``(problems, notes)``, one line for each principal that a statement lets in.
    ``owns_bucket`` tells whether an account is the bucket's, ``None`` where it is not known."""
    place = f"s3://{files.bucket}/{files.path}"
    problems: Dict[str, str] = {}
    notes: Dict[str, str] = {}
    for statement in statements:
        if statement.get("Effect") != "Allow" or not _reads(statement):
            continue
        reaches = _reaches(statement, files.bucket, files.path)
        if reaches is False:
            continue
        certain = bool(reaches) and not {"Condition", "NotPrincipal", "NotAction"} & set(statement)
        named = ["*"] if "NotPrincipal" in statement else _principals(statement)
        for one in named:
            if one != "*" and not _known(one):
                notes[one] = (
                    f"the bucket policy lets {one} read the objects under {place} straight from "
                    "S3, and it could not be judged who that is"
                )
                continue
            if one == "*" and not files.restricted:  # an allow list alone, and all are on it
                sure = certain and not any(
                    _stops(s, files.bucket, files.path, one) for s in statements
                )
                text = f"the bucket policy {'lets' if sure else 'may let'} anyone read"
                (problems if sure else notes)[one] = (
                    f"{text} the objects under {place} straight from S3, past the contract's list "
                    "of who may read a column"
                )
                continue
            kept = files.restricted if one == "*" else [files.kept_from(one)]
            who = "anyone" if one == "*" else one
            for identity in filter(None, kept):
                less = "it" if identity == one else identity
                denied = any(_stops(s, files.bucket, files.path, identity) for s in statements)
                account = _only_through_its_account(one, identity)
                owns = owns_bucket(account) if account and certain and not denied else False
                if account and owns is not False:
                    notes[identity] = _left_to_iam(account, identity, place, owns)
                elif certain and not denied:
                    problems[identity] = (
                        f"the bucket policy lets {who} read the objects under {place} straight "
                        f"from S3, past what the contract withholds from {less}"
                    )
                else:
                    notes[identity] = (
                        f"the bucket policy may let {who} read the objects under {place} straight "
                        f"from S3, past what the contract withholds from {less}; it could not be "
                        "judged, as the statement has a condition, an exception, a wildcard "
                        "inside its resource or a Deny beside it"
                    )
            if one != "*" and kept == [None] and files.not_on_the_list(one):
                notes[one] = (
                    f"the bucket policy lets {one} read the objects under {place} straight from "
                    "S3, and the contract's list of who may read a column does not name it; "
                    "whether it should could not be judged"
                )
    return list(problems.values()), [text for key, text in notes.items() if key not in problems]


def _governed(expose_id: str, expose: Mapping[str, Any], binding: Mapping[str, Any]) -> Any:
    """The table's :class:`~fluid_build.iac.providers.aws_lf_files.GovernedFiles`, ``None`` for
    a policy that validate and apply refuse."""
    from fluid_build.iac.base import UnsupportedBindingError
    from fluid_build.iac.providers.aws import lf_governance
    from fluid_build.iac.providers.aws_lf_files import governed_files, table_path

    exposure = {**expose, "exposeId": expose_id, "binding": binding}
    loc = binding.get("location") or {}
    place = (expose_id, str(loc.get("bucket") or ""), table_path(loc) or "")
    try:
        exclusions, row_filters, _views = lf_governance(exposure, binding, 0)
        return governed_files(place, exposure, binding, 0, exclusions, row_filters)
    except (UnsupportedBindingError, ValueError):
        return None


def restricted_files_dimension(
    expose_id: str,
    expose: Mapping[str, Any],
    binding: Mapping[str, Any],
    *,
    region: str,
    factory: ClientFactory,
) -> Optional[Dict[str, Any]]:
    """The ``restrictedFiles`` dimension, or ``None`` where nobody is restricted."""
    from fluid_build.iac.providers.aws_lf_files import policy_statements

    if not ((binding.get("governance") or {}).get("lakeFormation") or {}).get("grants"):
        return None
    files = _governed(expose_id, expose, binding)
    bucket = str((binding.get("location") or {}).get("bucket") or "")
    if not bucket or (files and not files.restricted and not files.columns.allowed):
        return None

    def unjudged(why: str) -> Dict[str, Any]:
        return {
            "status": "warn",
            "message": f"Files of restricted readers: {why}, so whether the policy of bucket "
            f"{bucket} lets a reader past what the contract withholds could not be judged",
        }

    if files is None:
        return unjudged("fluid validate refuses the contract's access policy")
    owners: Dict[str, Optional[bool]] = {}
    s3: Any = None

    def owns_bucket(account: str) -> Optional[bool]:
        """The call that has just read the policy, for the owner it names: S3 refuses it (403)
        where that is not the bucket's owner."""
        if account not in owners:
            try:
                s3.get_bucket_policy(Bucket=bucket, ExpectedBucketOwner=account)
                owners[account] = True
            except Exception as exc:  # noqa: BLE001 - not known, which is a note
                from fluid_build.cli._verify_athena import _error_code

                refused = _error_code(exc) == "AccessDenied"
                owners[account] = False if refused else None
        return owners[account]

    try:
        s3 = factory("s3", region)
        policy = s3.get_bucket_policy(Bucket=bucket).get("Policy")
    except Exception as exc:  # noqa: BLE001 - reported, never a pass
        from fluid_build.cli._verify_athena import _error_code

        code = _error_code(exc)
        if code == "NoSuchBucketPolicy":
            policy = '{"Statement": []}'
        else:
            LOG.warning("verify_lf_files could not read the policy of %s: %s", bucket, code)
            return unjudged(f"s3:GetBucketPolicy failed ({code or type(exc).__name__})")
    statements = policy_statements(policy)
    if statements is None:
        return unjudged("the bucket policy could not be read")
    problems, notes = _judged(statements, files, owns_bucket)
    clean = "the bucket policy lets no restricted reader read the objects from S3"
    return {
        "status": "fail" if problems else "warn" if notes else "pass",
        "message": "Files of restricted readers: " + "; ".join([*(problems or [clean]), *notes]),
    }


__all__ = ["restricted_files_dimension"]
