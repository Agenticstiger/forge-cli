# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The stops for a state another contract or environment already uses.

Two contract ids can lead to one state location, ``orders-v1`` and ``orders_v1`` for one, and
on a disk that ignores case two environments can (``Prod`` and ``prod``). A plan would then read
the other's resources as its own. :mod:`fluid_build.iac.state_owner` says whose a state is; this
module turns that into what a run does:

- :func:`check_folder`, before anything is initialised (local state): the environment's folder
  is spelled as asked, and the state in it is not recorded for the other id;
- :func:`take_empty_folder`, when the workdir is made: what a folder without state says is dropped;
- :func:`check_state`, before every ``tofu plan`` and before a saved plan is applied: the state
  names another contract and not this one, so the run stops; when it names both, the run says so
  once and goes on;
- :func:`owner_check`, before state from an older location is copied to this run's: the same, so
  a run that stops has not taken a copy of the other contract's state;
- :func:`review_removals`, on the saved plan: a resource that names the other contract, or
  neither when the state holds both, is not deleted unless ``--allow-data-loss`` is given, and
  the message has the command that separates the two without deleting anything;
- :func:`record_owner`, before ``tofu apply`` and the hooks around it: local state is recorded
  as this contract's;
  :func:`carry_record` takes the record along with state copied to an environment's own folder.

Nothing is moved, and a contract that shares its location with nobody is never stopped or told
anything: its state is read, and the record of its local state written, without a word.
"""

from __future__ import annotations

import contextlib
import logging
import os
import shlex
from dataclasses import replace
from pathlib import Path
from typing import Any, Callable, List, Mapping, Optional, Sequence, Tuple

from fluid_build._contract_loader import CLIError
from fluid_build.attribution.keys import KEY_PRODUCT_HASH, KEY_PRODUCT_ID, product_hash
from fluid_build.cli.console import cprint_literal
from fluid_build.iac import state_owner
from fluid_build.iac.backend import backend_location
from fluid_build.iac.state_migration import StateMigrationError, parse_state, read_state
from fluid_build.util.own_files import check_folder as check_own_folder

#: The state is another contract's.
OTHER_CONTRACT = "state_of_another_contract"
#: The environment's folder is another environment's, spelled in other case.
OTHER_ENVIRONMENT = "state_of_another_environment"
#: The plan deletes resources that name another contract, or neither in a state that holds two.
REMOVES = "state_removes_another_contract"
#: The stops a read of the state (``fluid diff``) meets before it reads.
EVENTS = frozenset({OTHER_CONTRACT, OTHER_ENVIRONMENT})

FLAG = "--allow-data-loss"

#: Where the local backend keeps state in a workdir, and that of the workspaces beside it.
_STATE_FILE, _WORKSPACES = "terraform.tfstate", "terraform.tfstate.d"

#: Why one state can hold two contracts' resources.
_WHY = "Ids that differ only in punctuation or case can lead to one state location"

#: Where one of two contracts runs from then on. With remote state too: both ids lead to one
#: workdir, and OpenTofu refuses a workdir whose state location changes between runs.
_OWN_FOLDER = (
    "in a project folder of its own (--workspace-dir names one for fluid apply, diff and verify)"
)

#: What the printed command says when it does not write, in the shell it is run in.
_ALREADY_THERE = (
    "{ echo 'Nothing was copied: a state is there already, or it could not be written. If this "
    "ran before, go on with the next step.' >&2; false; }"
)

#: Resources one message lists before it counts the rest.
_MAX_LISTED = 20

#: Where the command that separates a state goes when it names more resources than that.
SEPARATE_FILE = "separate-state.sh"


def _refusal(event: str, error: str, fixes: List[str], **context: Any) -> CLIError:
    refused = CLIError(1, event, {"error": error, **context})
    refused.suggestions = fixes
    return refused


# --------------------------------------------------------------------------- before the init


def check_folder(target: Any) -> None:
    """Refuse a local workdir whose state is another environment's, or is recorded for another
    contract that leads to it. Only a workdir that holds state is looked at: one a dry run or a
    run with remote state left behind is nobody's."""
    if target.backend is not None or not _holds_state(target.workdir):
        return
    try:
        path, root = state_owner.record_path(target.workdir, target.project)
        check_own_folder(path, root=root)
    except OSError:
        return  # a link leads out of the project: ``make_workdir`` refuses it, naming it
    if target.env is not None:
        spelled = state_owner.spelled_on_disk(target.workdir)
        if spelled is not None:
            raise _other_environment(target, spelled)
    recorded = state_owner.recorded_id(target.workdir)
    if target.place is not None and recorded and target.place.leads_here(recorded):
        raise _other_contract(target, [recorded], "holds the OpenTofu state recorded for")


def take_empty_folder(target: Any) -> None:
    """A workdir without state is nobody's, whatever a dry run, a failed apply or a removed state
    left in it. Once this run's state is there, another contract's record or the spelling of
    another environment would say it is theirs: the record goes, and the folder gets the name
    asked for. A folder that holds state is not touched.

    When either cannot be done the run goes on, on the same folder: a disk that ignores case
    takes both spellings for it. That is safe because it holds no state, so nothing of another
    contract or environment is read or changed. What is left behind then costs one stop, by
    :func:`check_folder`, once this run's state is there: at the latest at the next run. It
    names the command that does what failed here."""
    if target.backend is not None or _holds_state(target.workdir):
        return
    recorded = state_owner.recorded_id(target.workdir)
    if target.place is not None and recorded and target.place.leads_here(recorded):
        with contextlib.suppress(OSError):
            (target.workdir / state_owner.RECORD_NAME).unlink()
    spelled = state_owner.spelled_on_disk(target.workdir) if target.env is not None else None
    if spelled is not None:
        with contextlib.suppress(OSError):
            target.workdir.with_name(spelled).rename(target.workdir)


def _holds_state(workdir: Path) -> bool:
    """Local state in ``workdir`` itself, a ``TF_WORKSPACE``'s included. Not in a folder below
    it: that is an environment's own."""
    return (workdir / _STATE_FILE).is_file() or (workdir / _WORKSPACES).is_dir()


def _other_environment(target: Any, spelled: str) -> CLIError:
    asked = Path(_full(target.workdir))
    there, between = asked.with_name(spelled), asked.with_name(f"{spelled}.renamed")
    rename = " && ".join(
        f"mv {shlex.quote(str(old))} {shlex.quote(str(new))}"
        for old, new in ((there, between), (between, asked))
    )
    return _refusal(
        OTHER_ENVIRONMENT,
        f"{there} holds the OpenTofu state of environment {spelled!r}, and this disk ignores "
        f"case, so --env {target.env} leads to the same folder. A plan would read "
        f"{spelled!r}'s resources as {target.env!r}'s own. Nothing was changed.",
        [
            f"If you meant that environment, run this again with --env {spelled}.",
            f"If it was renamed to {target.env}, rename its folder: {rename}",
            "If they are two environments, rename one, in its overlay file and in --env.",
        ],
        state=target.location,
        env=target.env,
        other_env=spelled,
    )


def _place_name(target: Any) -> str:
    """The state's location. A folder in full: a run for a contract outside the working
    directory moves into that contract's folder, and what it prints is used where it started."""
    return _full(target.workdir) if target.backend is None else backend_location(target.backend)


def _full(path: Path) -> str:
    return os.path.abspath(path)


def _other_contract(
    target: Any, others: List[str], how: str, *, older: Optional[Any] = None
) -> CLIError:
    """The refusal of ``target``'s state, or of the ``older`` one a run would copy to it."""
    place = target.place
    named = " and ".join(repr(other) for other in others)
    return _refusal(
        OTHER_CONTRACT,
        f"{_place_name(older or target)} {how} contract {named}, and this run is for "
        f"{place.contract_id!r}. {_WHY}, and a plan would read the other contract's resources as "
        "its own and change or remove them. Nothing was changed.",
        _ways_out(target, older),
        state=(older or target).location,
        contract=place.contract_id,
        other_contracts=others,
    )


def _ways_out(target: Any, older: Optional[Any] = None) -> List[str]:
    place, there = target.place, older or target
    leave = _leave_it(target) if older is not None and target.env is not None else None
    if target.backend is None:
        record = shlex.quote(_full(there.workdir / state_owner.RECORD_NAME))
        return [
            leave
            or "To keep both, give one of the two contracts another id, or run each "
            + f"{_OWN_FOLDER}.",
            f"If the contract was renamed to {place.contract_id} and this state is its own, record "
            + "that and run this again. To record it: "
            + f"rm -f {record} && printf '%s\\n' {shlex.quote(place.contract_id)} > {record}",
        ]
    own = backend_location(state_owner.own_key(place, target.backend))
    runs = "every run" if target.env is None else f"every run with --env {target.env}"
    fixes = [
        leave
        or f"To keep both, run {place.contract_id} {_OWN_FOLDER}, and name a location of its own "
        + f"for it on {runs}: --state-backend {shlex.quote(own)}",
        f"If the contract was renamed to {place.contract_id} and this state is its own, name "
        + f"this location on {runs}: --state-backend {shlex.quote(_place_name(there))}",
    ]
    if target.env is not None:
        fixes.append(
            "A location you name is used as it is for every environment, so name another one for "
            + "each: with one for all of them, they would share a state."
        )
    return fixes


def _leave_it(target: Any) -> str:
    """The answer for state kept without an environment that is the other contract's."""
    from ._apply_opentofu_engine import _owner_command

    return (
        f"If it is the other contract's, run: {_owner_command(target)} default (leaves it "
        f"untouched and starts {target.env} empty)."
    )


# --------------------------------------------------------------------------- before the plan


def check_state(target: Any, env: Mapping[str, str], *, announce: bool = True) -> None:
    """Stop when the state names another contract that leads to its location, and not this one.

    Runs after the workdir's ``tofu init`` and any state move. The state is read once
    (:func:`_resources`), and only when it can be shared: never for a location the operator
    spelled, for local state already recorded for this contract, or for a workdir with none.
    ``announce=False`` (``fluid diff``) leaves out the line for a state that names both.
    """
    place = target.place
    if place is None:
        return
    local = target.backend is None
    if local and state_owner.recorded_id(target.workdir) == place.contract_id:
        return
    if not local or _holds_state(target.workdir):
        _compare(target, env, announce)


def record_owner(target: Any, logger: logging.Logger) -> None:
    """Record the local state ``tofu apply`` is about to write as this contract's. A plan does
    not, unless it copied state here (:func:`carry_record`): another contract may still be the
    first to apply. Not in a workdir with workspaces, where one record would speak for all of
    them."""
    place = target.place
    if place is None or target.backend is not None or (target.workdir / _WORKSPACES).exists():
        return
    if state_owner.recorded_id(target.workdir) == place.contract_id:
        return
    check_folder(target)  # another run may have recorded the folder and applied since the plan
    try:
        state_owner.write_contract_record(place.contract_id, target.workdir, target.project)
    except OSError as exc:
        logger.warning("the contract of %s could not be recorded: %s", target.workdir, exc)


def carry_record(target: Any, source: Mapping[str, Any], logger: logging.Logger) -> None:
    """The record of ``source``, once its state is copied to ``target``'s location, goes along:
    the operator may have written it for a contract that state does not name. Only then, so
    a run that stops before the copy leaves no record for state it did not bring."""
    if target.place is None or "local" not in source:
        return
    if state_owner.recorded_id(Path(source["local"]["path"]).parent) == target.place.contract_id:
        record_owner(target, logger)


def owner_check(
    target: Any,
) -> Optional[Callable[[Sequence[Mapping[str, Any]], Mapping[str, Any]], None]]:
    """What :mod:`fluid_build.iac.state_migration` asks before it copies an older location's state
    to ``target``'s, or reads it as the pending one: raises when it is the other contract's."""
    place = target.place
    if place is None:
        return None

    def check(resources: Sequence[Mapping[str, Any]], source: Mapping[str, Any]) -> None:
        if "local" in source:
            older = replace(target, workdir=Path(source["local"]["path"]).parent)
            recorded = state_owner.recorded_id(older.workdir)
            if recorded == place.contract_id:
                return
            if recorded and place.leads_here(recorded):
                how = "holds the OpenTofu state recorded for"
                raise _other_contract(target, [recorded], how, older=older)
        else:
            older = replace(target, backend=dict(source))
        _owners(target, resources, older=older)

    return check


def _owners(
    target: Any, resources: Sequence[Mapping[str, Any]], *, older: Optional[Any] = None
) -> state_owner.Owners:
    """Whose ``resources`` are, or the refusal when they are another contract's alone."""
    place, how = target.place, "holds the OpenTofu state of"
    found = state_owner.owners(place, resources)
    if found.others and not found.this:
        raise _other_contract(target, sorted(found.others), how, older=older)
    if resources and place.folder is not None and not found.this:
        # Nobody is named: how the folder is spelled is all there is to go by.
        spelled = state_owner.spelled_on_disk(place.folder)
        if spelled is not None:
            raise _other_contract(target, [spelled], how, older=older)
    return found


def _compare(target: Any, env: Mapping[str, str], announce: bool) -> None:
    place = target.place
    found = _owners(target, _resources(target, env))
    if found.others and announce:
        counted = ", ".join(f"{n} of {other!r}" for other, n in sorted(found.others.items()))
        cprint_literal(
            f"  ⚠️  {_place_name(target)} holds resources that name another contract beside "
            f"{place.contract_id!r}: {counted}. {_WHY}. A plan that would delete one of them "
            f"stops unless {FLAG} is given."
        )


def _resources(target: Any, env: Mapping[str, str]) -> Sequence[Mapping[str, Any]]:
    """The resources of the run's state. A local file is read as it is, with no ``tofu``. One
    that is encrypted or cannot be read goes through ``tofu state pull``, as remote state does,
    so what is wrong with it is said as OpenTofu says it; so does a workdir with workspaces,
    since only OpenTofu knows which one is selected."""
    from ._apply_opentofu_engine import _encryption_failure

    if target.backend is None and not (target.workdir / _WORKSPACES).exists():
        try:
            text = (target.workdir / _STATE_FILE).read_text(encoding="utf-8")
            if "encrypted_data" not in text:
                return parse_state(text).resources
        except (OSError, ValueError, StateMigrationError):
            pass  # read again below, where a failure stops the run in OpenTofu's words
    try:
        return read_state(target.workdir, env).resources
    except StateMigrationError as exc:
        raise _encryption_failure(str(exc)) or CLIError(
            1, exc.code, {"error": str(exc), "state": target.location}
        ) from None


# --------------------------------------------------------------------------- the saved plan


def may_remove(target: Any, changes: Mapping[str, int]) -> bool:
    """Does the plan have to be read back for :func:`review_removals`?"""
    return target.place is not None and int(changes.get("remove", 0)) > 0


def review_removals(
    target: Any,
    args: Any,
    logger: logging.Logger,
    changes: Mapping[str, int],
    shown: Optional[Mapping[str, Any]],
    env: Mapping[str, str],
    *,
    enforce: bool = True,
) -> None:
    """Stop a plan that deletes or replaces a resource naming the other contract, unless
    ``--allow-data-loss`` is given. Before the data-loss gate, which does not say whose the
    resources are: its flag would otherwise be given without knowing. A plan that
    cannot be read back stops too, when the state names the other contract. With
    ``enforce=False`` (``fluid plan --tofu``) it only says that the apply will stop."""
    if not may_remove(target, changes):
        return
    place, allowed = target.place, bool(getattr(args, "allow_data_loss", False))
    if shown is None:
        if enforce and not allowed and state_owner.owners(place, _resources(target, env)).others:
            raise _refusal(
                REMOVES,
                f"the plan removes resources from {_place_name(target)}, which holds resources of "
                "another contract too, and it could not be read back, so it cannot be told whose "
                "they are. Nothing was applied.",
                [f"Run this again, or pass {FLAG} if every removal is wanted."],
                state=target.location,
            )
        return
    removed = state_owner.removed_of_others(place, shown)
    if not removed:
        return
    # As the plan refreshed it: a marker the operator has just corrected counts.
    held = state_owner.planned_from(shown)
    found = state_owner.owners(place, _resources(target, env) if held is None else held)
    if not (found.this and found.others):
        # What names neither is this contract's own: nobody else is in the state.
        removed = [r for r in removed if r.other]
    if not removed:
        return
    others = sorted({*found.others, *(r.other for r in removed if r.other)})
    what = _whose(place, removed)
    if not enforce:
        cprint_literal(
            f"  ⚠️  this plan deletes {what}: `fluid apply` will stop unless given {FLAG}"
        )
        return
    if not allowed:
        raise _refusal(
            REMOVES,
            f"the plan deletes {what}. {_WHY}, here {_place_name(target)}. Nothing was applied.",
            _ways_to_separate(target, removed, others),
            state=target.location,
            contract=place.contract_id,
            other_contracts=others,
            resources=[r.address for r in removed],
        )
    cprint_literal(f"\n  ⚠️  {FLAG}: the plan deletes {what}")
    logger.warning(
        "%s: the plan deletes %d resource(s) that name another contract, or neither of two",
        FLAG,
        len(removed),
    )


def _whose(place: Any, removed: Sequence[state_owner.Removed]) -> str:
    """The removals in words: the ones that name the other contract, then the ones that name
    nobody."""
    named = [r for r in removed if r.other]
    nobody = [r.address for r in removed if not r.other]
    parts = []
    if named:
        others = " and ".join(repr(other) for other in sorted({r.other for r in named}))
        parts.append(
            f"{len(named)} resource(s) that name contract {others}, not {place.contract_id!r}: "
            + _listed([r.address for r in named])
        )
    if nobody:
        parts.append(
            f"{len(nobody)} resource(s) that name no contract, in a state that holds two: "
            + _listed(nobody)
        )
    return "; and ".join(parts)


def _listed(addresses: Sequence[str]) -> str:
    more = len(addresses) - _MAX_LISTED
    return ", ".join(addresses[:_MAX_LISTED]) + (f" and {more} more" if more > 0 else "")


def _ways_to_separate(
    target: Any, removed: Sequence[state_owner.Removed], others: Sequence[str]
) -> List[str]:
    """How to go on when a state holds two contracts: first the way that deletes nothing. This
    contract gets a copy of the state without what its plan would delete, which is all that is
    not declared by it. It keeps its id: every address is made from that."""
    this = target.place.contract_id
    other = " and ".join(repr(name) for name in others)
    forget = [r.address for r in removed if not r.replaced]
    nobody = [r.address for r in removed if not r.replaced and not r.other]
    shared = [r.address for r in removed if r.replaced and r.other]
    unclear = [r.address for r in removed if r.replaced and not r.other]
    fixes = []
    if forget:
        fixes.append(_separate(target, forget))
        if nobody:
            fixes.append(
                f"That command forgets what names no contract too. Take out of it what is {this}'s "
                "own and is really to go: a grant that is forgotten stays in the cloud and still "
                f"gives access. Look at: {_listed(nobody)}"
            )
        fixes.append(
            f"Then run {other} as before: its plan stops the same way, with the command for a copy "
            "of its own. The state here is nobody's after that."
        )
    # What is replaced is declared by this contract, so a copy of the state would keep it.
    if shared:
        fixes.append(
            f"{this} and {other} both declare these: {_listed(shared)}. One object can have one "
            "owner. Give it another name in one of the two contracts, or take it out of one, and "
            f"run this again. {FLAG} replaces the other contract's object."
        )
    if unclear:
        fixes.append(
            f"{this} declares these, and they name no contract: {_listed(unclear)}. If {other} "
            "declares one too, give it another name in one of the two, or take it out of one. If "
            f"they are {this}'s alone, replacing them needs {FLAG}."
        )
    fixes += [
        f"If an object that names {other} is {this}'s own, because the contract was renamed, set "
        f"its marker to the new id, or this stops again each time: {KEY_PRODUCT_ID} to {this} (a tag, a "
        "label, or a parameter of a Glue table; on Snowflake the product line of the comment), and "
        f"{KEY_PRODUCT_HASH}, where it has one, to {product_hash(this)}.",
        f"If all of them are really to be deleted, run this again with {FLAG}.",
    ]
    return fixes


def _separate(target: Any, forget: Sequence[str]) -> str:
    """The step that gives this contract its own state: a copy, with ``forget`` left out."""
    this, workdir = target.place.contract_id, _full(target.workdir)
    if (
        target.encryption is not None
        or (target.workdir / _WORKSPACES).exists()
        or os.environ.get("TF_WORKSPACE", "default") not in ("", "default")
    ):
        return (
            f"To keep both and delete nothing, give {this} a copy of this state at a location of "
            "its own, and remove there with `tofu state rm` what this plan would delete. There is "
            "no command here for state that is encrypted or in an OpenTofu workspace."
        )
    addresses = " ".join(shlex.quote(address) for address in forget)
    if target.backend is None:
        below = shlex.quote(os.path.relpath(workdir, _full(target.project)))
        copy = f'"$NEW"/{below}'
        command = (
            f"{{ test ! -e {copy}/{_STATE_FILE} || {_ALREADY_THERE}; }} && "
            f"mkdir -p {copy} && cp {shlex.quote(workdir)}/{_STATE_FILE} {copy}/copy.tfstate && "
            f"tofu state rm -state={copy}/copy.tfstate {addresses} && "
            f"mv {copy}/copy.tfstate {copy}/{_STATE_FILE}"
            # The record would refuse the other contract its copy.
            f" && rm -f {shlex.quote(workdir)}/{state_owner.RECORD_NAME}"
        )
        before = "set NEW to the full path of a project folder of its own, then run"
        after = 'run it with --workspace-dir "$NEW" (fluid apply, diff and verify)'
    else:
        own = state_owner.own_key(target.place, target.backend)
        location = backend_location(own)
        get, put = _copy_commands(target.backend, own)
        # By object, not with ``tofu state pull``: forge keeps the workdir's OpenTofu data outside
        # the project (``iac/data_dir.py``), so a plain ``tofu`` there is not initialised.
        command = (
            f'cd "$(mktemp -d)" && {get} && tofu state rm -state=copy.tfstate {addresses}'
            f" && {{ {put} || {_ALREADY_THERE}; }} && rm copy.tfstate*"
        )
        before = "run"
        after = f"run it {_OWN_FOLDER}, each time with --state-backend {shlex.quote(location)}"
        if target.env is not None:
            after += f" and --env {target.env}, and another location for each other environment"
    command = _command_or_file(target, command, len(forget))
    return (
        f"To keep both and delete nothing, give {this} a state of its own. Keep its id. First "
        f"{before}: {command}  Then {after}."
    )


def _copy_commands(shared: Mapping[str, Any], own: Mapping[str, Any]) -> Tuple[str, str]:
    """The commands that fetch the ``shared`` state as ``copy.tfstate`` and put it at ``own``.
    The second one writes only where there is no object yet: run again after the contract has
    applied, it would put the old state over the new one."""
    if "s3" in shared:
        source, bucket, key = shared["s3"], own["s3"]["bucket"], own["s3"]["key"]
        url = f"s3://{source['bucket']}/{source['key']}"
        return (
            f"aws s3 cp {shlex.quote(url)} copy.tfstate",
            f"aws s3api put-object --bucket {shlex.quote(bucket)} --key {shlex.quote(key)} "
            "--body copy.tfstate --if-none-match '*'",
        )
    old, new = (
        shlex.quote(f"gs://{block['gcs']['bucket']}/{block['gcs']['prefix']}/default.tfstate")
        for block in (shared, own)
    )
    return (
        f"gcloud storage cp {old} copy.tfstate",
        f"gcloud storage cp --if-generation-match=0 copy.tfstate {new}",
    )


def _command_or_file(target: Any, command: str, count: int) -> str:
    """``command``, or the line that runs it from a file when it names more resources than a
    message shows: a cut command would separate the state wrongly."""
    if count <= _MAX_LISTED:
        return command
    from fluid_build.util.own_files import write_text

    path = target.workdir / SEPARATE_FILE
    try:
        write_text(path, f"set -eu\n{command}\n", root=target.project, private=True)
    except OSError:
        return command
    return f"sh {shlex.quote(_full(path))}" + ("  (after export NEW)" if "$NEW" in command else "")
