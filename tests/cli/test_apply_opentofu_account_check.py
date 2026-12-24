# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``fluid apply`` and ``fluid plan --tofu`` compare an account the contract names with the one
the provider is given, before ``tofu init``.

The plan's own check reads an account locator (``data.snowflake_current_account``); an
``<organization>-<account>`` name is a name that data source does not return, so the engine asks
the plugin (``check_session``) before ``tofu`` starts. One call in ``_open_engine`` covers a
plan, an apply, its dry run, an apply of a saved plan and the apply after a build; this file
runs each of them. What could not be compared is said in one plain line that names the field
and the reason and holds no account.
"""

from __future__ import annotations

import logging
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable, Dict, List, Optional

import pytest

from fluid_build.cli import _apply_opentofu_engine as engine
from fluid_build.cli._common import CLIError
from fluid_build.iac import build_module
from fluid_build.iac.providers.snowflake import SnowflakeIacPlugin

pytestmark = [pytest.mark.unit, pytest.mark.provider]

_FIELD = "exposes[loans].binding.location.account"


class _Reached(Exception):
    """The run got past the account check, to ``tofu init``."""


def _contract(account: Optional[str]) -> Dict[str, Any]:
    location: Dict[str, Any] = {"database": "SHELF_DB", "schema": "LENDING", "table": "LOANS"}
    if account is not None:
        location["account"] = account
    return {
        "fluidVersion": "0.7.7",
        "kind": "DataProduct",
        "id": "library.lending.loans_v1",
        "name": "Library Loans",
        "exposes": [
            {
                "exposeId": "loans",
                "kind": "table",
                "binding": {
                    "platform": "snowflake",
                    "format": "snowflake_table",
                    "location": location,
                },
                "contract": {"schema": [{"name": "BOOK_ID", "type": "integer"}]},
            }
        ],
    }


@pytest.fixture
def init_reached(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> List[str]:
    """``_open_engine`` with everything but the account check stubbed, ending at ``tofu init``
    (which raises :class:`_Reached`). The settings the test sets are the only ones the provider
    is given: no profile of this machine is read."""
    taken: List[str] = []
    target = SimpleNamespace(
        backend=None, origin="default", workdir=tmp_path, encryption=None, location="local"
    )

    def emitted(plugin: Any, contract: Any, _target: Any, _logger: Any, **_how: Any) -> Any:
        return build_module(plugin, contract), []

    def reached(*_a: Any, **_k: Any) -> None:
        taken.append("init")
        raise _Reached

    for name in list(__import__("os").environ):
        if name.startswith(("SNOWFLAKE_", "SF_")):
            monkeypatch.delenv(name)
    monkeypatch.setenv("SNOWFLAKE_CONFIG_PATH", str(tmp_path / "no-profile"))
    monkeypatch.setattr(engine.runner, "tofu_path", lambda: "/usr/local/bin/tofu")
    monkeypatch.setattr(engine.runner, "require_tofu_version", lambda: None)
    monkeypatch.setattr(engine, "resolve_state_target", lambda *_a, **_k: target)
    monkeypatch.setattr(engine, "_check_plan_target", lambda *_a, **_k: None)
    monkeypatch.setattr(engine, "emit_module", emitted)
    monkeypatch.setattr(engine, "make_workdir", lambda _target: None)
    monkeypatch.setattr(engine, "write_module", lambda *_a: None)
    monkeypatch.setattr(engine, "write_dependency_lock", lambda *_a, **_k: None)
    monkeypatch.setattr(engine, "recorded_legacy_backend", lambda *_a, **_k: False)
    monkeypatch.setattr(engine.runner, "tofu_init", reached)
    return taken


def _args(**extra: Any) -> Any:
    return SimpleNamespace(provider=None, contract=None, dry_run=False, **extra)


def _plan_tofu(contract: Dict[str, Any]) -> Any:
    """``fluid plan --tofu``."""
    return engine._open_engine(_args(), logging.getLogger(__name__), contract)


def _apply(contract: Dict[str, Any]) -> Any:
    return engine.apply_via_opentofu(_args(), logging.getLogger(__name__), contract=contract)


def _dry_run(contract: Dict[str, Any]) -> Any:
    args = _args()
    args.dry_run = True
    return engine.apply_via_opentofu(args, logging.getLogger(__name__), contract=contract)


def _saved_plan(contract: Dict[str, Any]) -> Any:
    """``fluid apply`` of a plan.json that binds a saved OpenTofu plan."""
    return engine._open_engine(
        _args(), logging.getLogger(__name__), contract, bound={"planFile": "plan.tfplan"}
    )


def _after_build(contract: Dict[str, Any]) -> Any:
    """The apply after a build (``redeclare``): it opens the engine without a report."""
    return engine._open_engine(_args(), logging.getLogger(__name__), contract, with_report=False)


_PATHS: List[Callable[[Dict[str, Any]], Any]] = [
    _plan_tofu,
    _apply,
    _dry_run,
    _saved_plan,
    _after_build,
]
_IDS = ["plan-tofu", "apply", "dry-run", "saved-plan", "after-build"]


@pytest.fixture
def given(monkeypatch: pytest.MonkeyPatch) -> Callable[[str, str], None]:
    def set_name(org: str, name: str) -> None:
        monkeypatch.setenv("SNOWFLAKE_ORGANIZATION_NAME", org)
        monkeypatch.setenv("SNOWFLAKE_ACCOUNT_NAME", name)

    return set_name


@pytest.mark.parametrize("path", _PATHS, ids=_IDS)
def test_another_account_is_refused_on_every_path_before_tofu_init(
    path: Callable[[Dict[str, Any]], Any],
    given: Callable[[str, str], None],
    init_reached: List[str],
) -> None:
    given("otherorg", "elsewhere")
    with pytest.raises(CLIError) as refused:
        path(_contract("shelforg-main"))
    assert refused.value.event == "unsupported_binding"
    assert refused.value.context["kind"] == "snowflake-account"
    text = refused.value.context["error"] + " ".join(refused.value.context["remediation"])
    assert _FIELD in text
    assert "SNOWFLAKE_ACCOUNT_NAME" in text
    assert "shelforg" not in text and "otherorg" not in text and "elsewhere" not in text
    assert init_reached == []


@pytest.mark.parametrize("path", _PATHS, ids=_IDS)
def test_the_same_account_goes_on_to_tofu_init_and_says_nothing(
    path: Callable[[Dict[str, Any]], Any],
    given: Callable[[str, str], None],
    init_reached: List[str],
    capsys: pytest.CaptureFixture,
) -> None:
    given("ShelfOrg", "MAIN")
    with pytest.raises(_Reached):
        path(_contract("shelforg-main"))
    assert init_reached == ["init"]
    assert "was not checked" not in " ".join(capsys.readouterr().out.split())


@pytest.mark.parametrize("path", _PATHS, ids=_IDS)
def test_a_contract_that_names_no_account_gets_no_output_and_no_check(
    path: Callable[[Dict[str, Any]], Any],
    given: Callable[[str, str], None],
    init_reached: List[str],
    capsys: pytest.CaptureFixture,
) -> None:
    given("otherorg", "elsewhere")
    with pytest.raises(_Reached):
        path(_contract(None))
    out = " ".join(capsys.readouterr().out.split())
    assert "was not checked" not in out and "Note:" not in out


def test_an_account_locator_is_left_to_the_plans_own_check(
    given: Callable[[str, str], None], init_reached: List[str], capsys: pytest.CaptureFixture
) -> None:
    given("otherorg", "elsewhere")
    with pytest.raises(_Reached):
        _plan_tofu(_contract("xy12345"))
    assert "Note:" not in capsys.readouterr().out


@pytest.mark.parametrize("path", [_plan_tofu, _apply, _dry_run, _saved_plan], ids=_IDS[:4])
def test_what_could_not_be_compared_is_said_once_in_one_plain_line(
    path: Callable[[Dict[str, Any]], Any],
    init_reached: List[str],
    capsys: pytest.CaptureFixture,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    with pytest.raises(_Reached):
        path(_contract("shelforg-main"))
    out = " ".join(capsys.readouterr().out.split())  # the console wraps a long line
    assert out.count("was not checked") == 1, out
    assert out.count("Note:") == 1
    assert _FIELD in out
    assert "no organization and account name" in out
    assert "shelforg" not in out
    assert any("opentofu_account_not_compared" in record.getMessage() for record in caplog.records)
    assert not any("shelforg" in record.getMessage() for record in caplog.records)


def test_the_apply_after_a_build_does_not_say_it_again(
    init_reached: List[str], capsys: pytest.CaptureFixture, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    with pytest.raises(_Reached):
        _after_build(_contract("shelforg-main"))
    assert "was not checked" not in " ".join(capsys.readouterr().out.split())
    assert any("opentofu_account_not_compared" in record.getMessage() for record in caplog.records)


def test_a_profile_the_provider_reads_is_compared_when_it_can_be_read_safely(
    monkeypatch: pytest.MonkeyPatch, init_reached: List[str], tmp_path: Path
) -> None:
    profile = tmp_path / "profile"
    profile.write_text("[default]\norganization_name = 'shelforg'\naccount_name = 'main'\n")
    profile.chmod(0o600)
    monkeypatch.setenv("SNOWFLAKE_CONFIG_PATH", str(profile))
    with pytest.raises(_Reached):
        _plan_tofu(_contract("shelforg-main"))
    with pytest.raises(CLIError) as refused:
        _plan_tofu(_contract("shelforg-other"))
    assert refused.value.context["kind"] == "snowflake-account"


def test_a_profile_that_cannot_be_read_safely_is_said_not_compared(
    monkeypatch: pytest.MonkeyPatch,
    init_reached: List[str],
    tmp_path: Path,
    capsys: pytest.CaptureFixture,
) -> None:
    profile = tmp_path / "profile"
    profile.write_text("[default]\norganization_name = 'shelforg'\naccount_name = 'main'\n")
    profile.chmod(0o644)
    monkeypatch.setenv("SNOWFLAKE_CONFIG_PATH", str(profile))
    with pytest.raises(_Reached):
        _plan_tofu(_contract("shelforg-other"))
    out = " ".join(capsys.readouterr().out.split())
    assert "profile the provider reads could not be read safely" in out
    assert "shelforg" not in out


def test_a_plugin_without_the_capability_is_left_alone(capsys: pytest.CaptureFixture) -> None:
    eng = SimpleNamespace(plugin=object(), contract=_contract("shelforg-main"), env={})
    engine._refuse_other_account(eng, logging.getLogger(__name__), say=True)
    assert capsys.readouterr().out == ""


def test_the_plugin_names_each_field_it_could_not_compare(init_reached: List[str]) -> None:
    contract = _contract("shelforg-main")
    contract["exposes"].append(
        {
            **contract["exposes"][0],
            "exposeId": "fines",
            "binding": {**contract["exposes"][0]["binding"]},
        }
    )
    skipped = SnowflakeIacPlugin().check_session(contract, {})
    assert [item.label for item in skipped] == [
        "exposes[loans].binding.location.account",
        "exposes[fines].binding.location.account",
    ]
    assert len({item.reason for item in skipped}) == 1


def test_a_mismatch_still_refuses_on_the_apply_after_a_build(
    given: Callable[[str, str], None], init_reached: List[str], capsys: pytest.CaptureFixture
) -> None:
    """Only the not-compared line is left out of the apply after a build; a declared account that
    is not the provider's account stops it as it stops the first apply of the run."""
    given("otherorg", "elsewhere")
    with pytest.raises(CLIError) as refused:
        _after_build(_contract("shelforg-main"))
    assert refused.value.context["kind"] == "snowflake-account"
    assert init_reached == []


# --- the settings as the plugin's overlay hands them to the provider -------------------------
#
# ``SNOWFLAKE_ACCOUNT`` is split at its first ``-`` into the two names the provider reads and
# keeps the rest of the text, so ``org-acct.privatelink`` is the pair ``(org, acct.privatelink)``
# and a locator with a hyphenated region is a pair that is no organization at all.


@pytest.fixture
def settings_account(monkeypatch: pytest.MonkeyPatch) -> Callable[[str], None]:
    def set_account(value: str) -> None:
        monkeypatch.setenv("SNOWFLAKE_ACCOUNT", value)

    return set_account


@pytest.mark.parametrize(
    "written",
    [
        "shelforg-main",
        "SHELFORG-MAIN",
        "shelforg-main.privatelink",
        "shelforg-main.snowflakecomputing.com",
        "shelforg-main.privatelink.snowflakecomputing.com",
    ],
)
def test_the_same_account_written_in_the_settings_in_any_spelling_goes_on(
    written: str,
    settings_account: Callable[[str], None],
    init_reached: List[str],
    capsys: pytest.CaptureFixture,
) -> None:
    settings_account(written)
    with pytest.raises(_Reached):
        _plan_tofu(_contract("shelforg-main"))
    assert "was not checked" not in " ".join(capsys.readouterr().out.split())


def test_a_contract_that_reads_the_settings_variable_is_the_same_account(
    settings_account: Callable[[str], None],
    init_reached: List[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings_account("shelforg-main.privatelink")
    with pytest.raises(_Reached):
        _plan_tofu(_contract("{{ env.SNOWFLAKE_ACCOUNT }}"))


@pytest.mark.parametrize(
    "written",
    # app-shelforg-main: the provider joins the fields as they are (organization app), where the
    # connector drops an app- prefix, so they are not one account.
    ["otherorg-main", "shelforg-other", "shelforg-main2", "shelf-orgmain", "app-shelforg-main"],
)
def test_another_account_written_in_the_settings_is_refused(
    written: str, settings_account: Callable[[str], None], init_reached: List[str]
) -> None:
    settings_account(written)
    with pytest.raises(CLIError) as refused:
        _plan_tofu(_contract("shelforg-main"))
    assert refused.value.context["kind"] == "snowflake-account"
    assert init_reached == []


@pytest.mark.parametrize(
    "written, reason",
    [
        ("xy12345.eu-central-1", "do not hold a readable organization and account name"),
        ("xy12345.eu-central-2.aws", "do not hold a readable organization and account name"),
        ("xy12345", "is given no organization and account name"),
    ],
)
def test_settings_that_hold_a_locator_are_not_compared_and_not_refused(
    written: str,
    reason: str,
    settings_account: Callable[[str], None],
    init_reached: List[str],
    capsys: pytest.CaptureFixture,
) -> None:
    settings_account(written)
    with pytest.raises(_Reached):
        _plan_tofu(_contract("shelforg-main"))
    out = " ".join(capsys.readouterr().out.split())
    assert out.count("was not checked") == 1, out
    assert reason in out, out
    assert "xy12345" not in out and "shelforg" not in out


def test_the_note_spells_a_field_that_carries_a_line_break(
    capsys: pytest.CaptureFixture,
) -> None:
    """A label with a line break in an expose id must not start a line that looks like the
    next heading of the output."""
    skipped = SimpleNamespace(label="exposes[a\nError: x].binding.location.account", reason="why")
    plugin = SimpleNamespace(check_session=lambda _contract, _env: [skipped])
    eng = SimpleNamespace(plugin=plugin, contract={}, env={})
    engine._refuse_other_account(eng, logging.getLogger(__name__), say=True)
    out = capsys.readouterr().out
    assert not [line for line in out.splitlines() if line.startswith("Error:")]
    assert "was not checked" in " ".join(out.split())
