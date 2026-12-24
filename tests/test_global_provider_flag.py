# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The global ``--provider`` flag must agree with the provider registry.

`fluid providers` (help text: "List all discoverable infrastructure providers")
returned aws / databricks / datamesh_manager / gcp / local / redshift / snowflake (then;
``redshift`` and ``datamesh_manager`` have since been retired as providers), while the
global flag carried a hardcoded ``choices=["local","gcp","snowflake","aws",
"azure"]``. The two disagreed in BOTH directions:

* ``fluid --provider redshift`` -> ``invalid choice: 'redshift'`` for a
  provider the registry ships, and no pip-installed provider plugin could ever
  be passed at all.
* ``fluid --provider azure`` was accepted for a provider that is not registered.

Separately, ``fluid --provider local apply <snowflake contract>`` was accepted
and then silently discarded: the ``apply`` subparser re-registers ``--provider``
with ``default=None``, and argparse writes a subparser default onto the SAME
namespace the global parser already populated. The run went on to print
"OpenTofu engine — provider: snowflake" and apply to Snowflake.
"""

from __future__ import annotations

import pytest

from fluid_build.cli import _known_provider_names, build_parser


@pytest.fixture(scope="module")
def parser():
    return build_parser()


class TestChoicesComeFromTheRegistry:
    def test_the_flag_declares_no_stale_enum(self, parser):
        action = next(a for a in parser._actions if "--provider" in a.option_strings)
        assert action.choices is None, (
            "a hardcoded choices list cannot track a pluggable registry — "
            "validation belongs in _validate_global_args"
        )

    def test_every_registered_provider_is_accepted(self, parser):
        for name in _known_provider_names():
            args = parser.parse_args(["--provider", name, "providers"])
            assert args.provider == name

    def test_a_registry_provider_the_old_enum_rejected_now_parses(self, parser):
        # 'databricks' ships in the registry and was rejected by the enum.
        assert "databricks" in _known_provider_names()
        assert parser.parse_args(["--provider", "databricks", "providers"]).provider == "databricks"

    def test_an_unregistered_provider_is_reported_as_unknown(self):
        from fluid_build.cli import _validate_global_args

        class _Log:
            def __init__(self):
                self.errors = []

            def log_safe(self, level, message, **_kw):
                if level == "error":
                    self.errors.append(message)

        args = build_parser().parse_args(["--provider", "azure", "providers"])
        log = _Log()
        _validate_global_args(args, log, known_providers=["aws", "gcp", "local", "snowflake"])
        assert any("Unknown provider 'azure'" in e for e in log.errors)

    @pytest.mark.parametrize("verb", ["login", "status", "logout"])
    @pytest.mark.parametrize("name", ["azure", "gcp", "databricks"])
    def test_auth_has_a_provider_list_of_its_own(self, monkeypatch, capfd, verb, name):
        """``azure`` has a sign-in and no provider, and ``gcp`` signs in without a project."""
        from fluid_build.cli import auth, main

        asked = []

        async def handled(provider, *_args, **_kwargs):
            asked.append(provider)
            return 0

        monkeypatch.setattr(auth, f"handle_{verb}", handled)
        assert main(["auth", verb, name]) == 0
        said = "".join(capfd.readouterr())
        assert asked == [name]
        assert "Unknown provider" not in said and "requires --project" not in said

    def test_validation_fails_open_when_the_registry_is_unavailable(self):
        from fluid_build.cli import _validate_global_args

        class _Log:
            def __init__(self):
                self.errors = []

            def log_safe(self, level, message, **_kw):
                if level == "error":
                    self.errors.append(message)

        args = build_parser().parse_args(["--provider", "whatever", "providers"])
        log = _Log()
        _validate_global_args(args, log, known_providers=[])
        assert not any("Unknown provider" in e for e in log.errors)


class TestTheGlobalValueReachesTheSubcommand:
    @pytest.mark.parametrize(
        "argv",
        [
            ["--provider", "local", "apply", "c.fluid.yaml", "--yes"],
            ["--provider", "local", "plan", "c.fluid.yaml"],
        ],
    )
    def test_the_subparser_default_no_longer_clobbers_it(self, parser, argv):
        assert parser.parse_args(argv).provider == "local"

    @pytest.mark.parametrize(
        "argv",
        [
            ["apply", "c.fluid.yaml", "--provider", "aws", "--yes"],
            ["plan", "c.fluid.yaml", "--provider", "aws"],
        ],
    )
    def test_the_subcommand_flag_still_wins_when_given(self, parser, argv):
        assert parser.parse_args(argv).provider == "aws"

    @pytest.mark.parametrize(
        "argv",
        [["apply", "c.fluid.yaml", "--yes"], ["plan", "c.fluid.yaml"]],
    )
    def test_absent_everywhere_still_means_detect_from_the_contract(self, parser, argv):
        assert getattr(parser.parse_args(argv), "provider", None) is None

    def test_provider_config_is_not_swallowed_by_abbreviation(self, parser):
        """The reason apply re-registers --provider at all (cli/apply.py)."""
        args = parser.parse_args(["apply", "c.fluid.yaml", "--provider", "aws", "--yes"])
        assert getattr(args, "provider_config", None) is None


class TestTheCheckStaysOffTheColdPath:
    """Provider discovery imports every provider module — it must run only when
    a provider was actually requested (tests/perf/test_startup_budget.py)."""

    def _count_discovery(self, argv):
        import fluid_build.providers as registry
        from fluid_build.cli import main

        calls = []
        original = registry.discover_providers

        def _counting(*args, **kwargs):
            calls.append(1)
            return original(*args, **kwargs)

        registry.discover_providers = _counting
        try:
            main(argv)
        finally:
            registry.discover_providers = original
        return len(calls)

    def test_no_discovery_without_a_provider(self, monkeypatch):
        monkeypatch.delenv("FLUID_PROVIDER", raising=False)
        assert self._count_discovery(["version", "--short"]) == 0

    def test_discovery_runs_when_one_is_requested(self, monkeypatch):
        monkeypatch.delenv("FLUID_PROVIDER", raising=False)
        assert self._count_discovery(["--provider", "snowflake", "version", "--short"]) == 1


class TestTheAutoSentinelIsNotAProviderName:
    """``fluid generate iac --provider`` defaults to ``auto`` — "detect from the
    contract" — and that default lands on the SAME ``args.provider`` the global
    flag populates. Validating it against the registry rejected every
    `fluid generate iac` run with exit 2."""

    def test_auto_parses_and_is_not_rejected(self):
        from fluid_build.cli import _PROVIDER_AUTO, _validate_global_args, build_parser

        class _Log:
            def __init__(self):
                self.errors = []

            def log_safe(self, level, message, **_kw):
                if level == "error":
                    self.errors.append(message)

        args = build_parser().parse_args(["generate", "iac", "c.fluid.yaml"])
        assert args.provider == _PROVIDER_AUTO
        log = _Log()
        _validate_global_args(args, log, known_providers=["aws", "gcp", "local", "snowflake"])
        assert not any("Unknown provider" in e for e in log.errors)
