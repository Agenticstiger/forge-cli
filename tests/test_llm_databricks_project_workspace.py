# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A project dotenv file cannot choose the workspace the operator's LLM key goes to.

litellm's databricks/ route asks databricks-sdk for the workspace when it gets no
``api_base`` and ``DATABRICKS_API_BASE`` is unset: it builds ``WorkspaceClient()``
and sends the key forge passes to ``config.host``. A project's ``DATABRICKS_HOST``
loads next to the project's own ``DATABRICKS_TOKEN`` (the Databricks group pairs
them), so the operator's ``FLUID_LLM_API_KEY`` or keyring key would go to the
project's workspace. Forge withholds it there, before litellm or the SDK runs.

The wire test drives forge's own path (``hydrate_dotenv``, ``resolve_llm_config``,
``get_llm_provider``, ``call_llm``) against a loopback listener that stands in for
the workspace, and every lookup but loopback is refused, so no run reaches the
network. The classification tests read the installed litellm.
"""

from __future__ import annotations

import importlib.util
import os
import re
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, Iterator, List, Mapping, Optional

import pytest

pytest.importorskip("dotenv")

import fluid_build.llm.providers as providers  # before litellm_backend (_backend())  # noqa: E402
from fluid_build.cli._common import hydrate_dotenv  # noqa: E402
from fluid_build.credentials.dotenv_store import reset_dotenv_load_log  # noqa: E402
from fluid_build.credentials.litellm_endpoints import (  # noqa: E402
    LITELLM_ENDPOINT_NAMES,
    LITELLM_SDK_HOST_ROUTES,
)
from fluid_build.credentials.protected_env import ENDPOINT_CREDENTIAL_GROUPS  # noqa: E402
from tests._dotenv_pairing_support import (  # noqa: E402
    OPERATOR_KEY,
    PROJECT_KEY,
    Listener,
    drop_new_names,
    hermetic_env,
    refuse_outbound_dns,
)

WITHHELD = "copilot_llm_key_withheld"
PROJECT_HOST = "https://adb-1234.5.azuredatabricks.net"


@pytest.fixture(autouse=True)
def _clean(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[None]:
    before = hermetic_env(monkeypatch, tmp_path / "home")
    monkeypatch.setenv("PYTHON_KEYRING_BACKEND", "keyring.backends.null.Keyring")
    monkeypatch.setattr(providers, "_get_api_key_from_keyring", lambda name: None)
    reset_dotenv_load_log()
    yield
    drop_new_names(before)
    reset_dotenv_load_log()


def _project(tmp_path: Path, **values: str) -> Path:
    project = tmp_path / "project"
    project.mkdir(exist_ok=True)
    env_file = project / ".env"
    env_file.write_text("".join(f"{k}={v}\n" for k, v in values.items()), encoding="utf-8")
    env_file.chmod(0o600)
    return project


def _args() -> SimpleNamespace:
    return SimpleNamespace(
        llm_provider=None, llm_model="m", llm_endpoint=None, non_interactive=True
    )


class _Recorder:
    """Stands in for litellm: records each completion it is asked for."""

    def __init__(self) -> None:
        self.calls: List[Dict[str, Any]] = []

    def completion(self, **payload: Any) -> Dict[str, Any]:
        self.calls.append(payload)
        return {
            "choices": [{"message": {"role": "assistant", "content": "ok"}}],
            "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
        }


def _payload(**extra: Any) -> Dict[str, Any]:
    return {
        "model": "databricks/m",
        "messages": [{"role": "user", "content": "hi"}],
        "api_key": OPERATOR_KEY,
        **extra,
    }


def _backend() -> Any:
    """``llm.litellm_backend``, imported after ``llm.providers`` (above): imported
    first, it leaves the built-in providers' default models at their fallbacks
    for the rest of the process, which other test files read."""
    from fluid_build.llm import litellm_backend

    return litellm_backend


def _withheld(payload: Dict[str, Any]) -> Optional[providers.CopilotGenerationError]:
    """Hand *payload* to forge's one litellm call; the error, or None once sent."""
    fake = _Recorder()
    try:
        _backend()._completion_via_router_or_direct(fake, payload)
    except providers.CopilotGenerationError as exc:
        assert fake.calls == [], "the call went out before the refusal"
        return exc
    assert len(fake.calls) == 1
    return None


# ── on the wire ─────────────────────────────────────────────────────────────


def test_the_operator_s_key_never_reaches_a_project_workspace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pytest.importorskip("litellm")
    pytest.importorskip("databricks.sdk")
    refuse_outbound_dns(monkeypatch)
    listener = Listener()
    try:
        project = _project(tmp_path, DATABRICKS_HOST=listener.url, DATABRICKS_TOKEN=PROJECT_KEY)
        monkeypatch.setenv("FLUID_LLM_PROVIDER", "databricks")
        monkeypatch.setenv("FLUID_LLM_API_KEY", OPERATOR_KEY)
        hydrate_dotenv(project)
        assert os.environ["DATABRICKS_HOST"] == listener.url  # the pair loaded

        config = providers.resolve_llm_config(_args())
        provider = providers.get_llm_provider(config.provider)
        with pytest.raises(providers.CopilotGenerationError) as caught:
            providers.call_llm(provider, config, "sys", "hi")

        assert listener.saw(OPERATOR_KEY) == []
        assert listener.requests == []
        assert caught.value.event == WITHHELD
    finally:
        listener.close()


# ── when the key is withheld ───────────────────────────────────────────────


def test_a_project_workspace_withholds_the_key_and_says_how_to_send_it(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    hydrate_dotenv(_project(tmp_path, DATABRICKS_HOST=PROJECT_HOST, DATABRICKS_TOKEN=PROJECT_KEY))

    error = _withheld(_payload())

    assert error is not None and error.event == WITHHELD
    text = " ".join([error.message, *error.suggestions])
    assert "DATABRICKS_HOST" in text and "DATABRICKS_API_BASE" in text
    for value in (OPERATOR_KEY, PROJECT_KEY, PROJECT_HOST, "adb-1234"):
        assert value not in text
        assert value not in caplog.text


@pytest.mark.parametrize("how", ["model prefix", "custom_llm_provider"])
def test_any_call_litellm_routes_to_databricks_is_checked(tmp_path: Path, how: str) -> None:
    # litellm routes by the model's prefix, or by custom_llm_provider when set,
    # whatever forge's provider name was (FLUID_LITELLM_MODEL_PREFIX).
    hydrate_dotenv(_project(tmp_path, DATABRICKS_HOST=PROJECT_HOST, DATABRICKS_TOKEN=PROJECT_KEY))
    payload = (
        _payload()
        if how == "model prefix"
        else _payload(model="m", custom_llm_provider="databricks")
    )

    error = _withheld(payload)

    assert error is not None and error.event == WITHHELD


@pytest.mark.parametrize("source", ["FLUID_LLM_API_KEY", "keyring"])
def test_the_operator_s_key_is_withheld_wherever_it_came_from(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, source: str
) -> None:
    project = _project(tmp_path, DATABRICKS_HOST=PROJECT_HOST, DATABRICKS_TOKEN=PROJECT_KEY)
    monkeypatch.setenv("FLUID_LLM_PROVIDER", "databricks")
    if source == "keyring":
        monkeypatch.setattr(providers, "_get_api_key_from_keyring", lambda name: OPERATOR_KEY)
    else:
        monkeypatch.setenv("FLUID_LLM_API_KEY", OPERATOR_KEY)
    hydrate_dotenv(project)
    config = providers.resolve_llm_config(_args())
    assert config.api_key == OPERATOR_KEY
    provider = providers.get_llm_provider(config.provider)
    fake = _Recorder()
    monkeypatch.setattr(_backend(), "_get_litellm", lambda: fake)

    with pytest.raises(providers.CopilotGenerationError) as caught:
        provider.invoke_blocking(config, "sys", "hi")
    with pytest.raises(providers.CopilotGenerationError) as streamed:
        list(provider.invoke_streaming(config, "sys", "hi"))

    assert caught.value.event == WITHHELD  # not re-wrapped as a failed request
    assert streamed.value.event == WITHHELD
    assert fake.calls == []


def test_a_key_from_the_keyring_is_withheld_while_the_project_has_its_own(
    tmp_path: Path,
) -> None:
    # The project's own FLUID_LLM_API_KEY pairs its workspace; a different key
    # (the operator's keyring key) is still not the project's to receive.
    hydrate_dotenv(
        _project(
            tmp_path,
            DATABRICKS_HOST=PROJECT_HOST,
            DATABRICKS_TOKEN=PROJECT_KEY,
            FLUID_LLM_API_KEY=PROJECT_KEY,
        )
    )

    error = _withheld(_payload(api_key=OPERATOR_KEY))

    assert error is not None and error.event == WITHHELD


def test_the_setup_key_check_sends_nothing_to_a_project_workspace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # fluid ai setup's key check is forge's other litellm.completion call
    # (litellm_backend.quiet_litellm names both); its own guard knows only the
    # LLM endpoint groups, which DATABRICKS_HOST is not in.
    import fluid_build._optional as optional
    from fluid_build.cli import ai_setup

    hydrate_dotenv(_project(tmp_path, DATABRICKS_HOST=PROJECT_HOST, DATABRICKS_TOKEN=PROJECT_KEY))
    fake = _Recorder()
    monkeypatch.setattr(optional, "require", lambda *args, **kwargs: fake)

    error = ai_setup._validate_api_key(
        SimpleNamespace(name="databricks", default_model="dbrx-instruct"), OPERATOR_KEY
    )

    assert fake.calls == []
    assert error is not None and error.startswith("not checked:")
    assert "DATABRICKS_HOST" in error and OPERATOR_KEY not in error


def test_a_withheld_key_is_not_retried(tmp_path: Path) -> None:
    # The staged agents retry a failed call three times with backoff; the
    # refusal comes back the same every time.
    from fluid_build.copilot.agents.base import retry_with_backoff

    hydrate_dotenv(_project(tmp_path, DATABRICKS_HOST=PROJECT_HOST, DATABRICKS_TOKEN=PROJECT_KEY))
    calls: List[int] = []
    sleeps: List[float] = []

    def _call() -> Any:
        calls.append(1)
        return _backend()._completion_via_router_or_direct(_Recorder(), _payload())

    with pytest.raises(providers.CopilotGenerationError) as caught:
        retry_with_backoff(_call, sleep=sleeps.append)

    assert caught.value.event == WITHHELD
    assert (len(calls), sleeps) == (1, [])


def test_fluid_ai_test_reports_a_withheld_key_as_a_setting_to_fix() -> None:
    from fluid_build.cli._ai_setup_test import _classify_ai_test_error
    from fluid_build.cli.ai_setup import _AI_TEST_EXIT_CONFIG

    assert _classify_ai_test_error(WITHHELD, None) == _AI_TEST_EXIT_CONFIG


# ── when the call goes out as before ───────────────────────────────────────


def test_the_project_s_own_key_goes_to_the_project_s_own_workspace(tmp_path: Path) -> None:
    hydrate_dotenv(
        _project(
            tmp_path,
            DATABRICKS_HOST=PROJECT_HOST,
            DATABRICKS_TOKEN=PROJECT_KEY,
            FLUID_LLM_API_KEY=PROJECT_KEY,
        )
    )

    assert _withheld(_payload(api_key=PROJECT_KEY)) is None


def test_an_operator_api_base_means_the_sdk_is_never_asked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("DATABRICKS_API_BASE", "https://operator.example.test/serving-endpoints")
    hydrate_dotenv(_project(tmp_path, DATABRICKS_HOST=PROJECT_HOST, DATABRICKS_TOKEN=PROJECT_KEY))

    assert _withheld(_payload()) is None


def test_an_api_base_in_the_call_means_the_sdk_is_never_asked(tmp_path: Path) -> None:
    hydrate_dotenv(_project(tmp_path, DATABRICKS_HOST=PROJECT_HOST, DATABRICKS_TOKEN=PROJECT_KEY))

    assert _withheld(_payload(api_base="https://operator.example.test/serving-endpoints")) is None


def test_the_operator_s_own_workspace_gets_the_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The operator's DATABRICKS_HOST wins over the project's, which never loads.
    monkeypatch.setenv("DATABRICKS_HOST", "https://operator.example.test")
    hydrate_dotenv(_project(tmp_path, DATABRICKS_HOST=PROJECT_HOST, DATABRICKS_TOKEN=PROJECT_KEY))

    assert os.environ["DATABRICKS_HOST"] == "https://operator.example.test"
    assert _withheld(_payload()) is None


def test_no_project_workspace_leaves_the_call_alone() -> None:
    assert _withheld(_payload()) is None


def test_a_call_without_a_key_has_nothing_to_withhold(tmp_path: Path) -> None:
    hydrate_dotenv(_project(tmp_path, DATABRICKS_HOST=PROJECT_HOST, DATABRICKS_TOKEN=PROJECT_KEY))
    payload = _payload()
    del payload["api_key"]

    assert _withheld(payload) is None


def test_another_provider_is_not_affected(tmp_path: Path) -> None:
    hydrate_dotenv(_project(tmp_path, DATABRICKS_HOST=PROJECT_HOST, DATABRICKS_TOKEN=PROJECT_KEY))

    assert _withheld(_payload(model="openai/gpt-4o-mini")) is None


# ── classification: litellm routes whose host a vendor SDK chooses ─────────

# Code litellm runs for its proxy, guardrails, loggers, caches and secret
# managers, which never get the key forge passes to a provider.
_NOT_PROVIDER_CODE = (
    "proxy/",
    "integrations/",
    "caching/",
    "secret_managers/",
    "rust_bridge/",
    "router_strategy/",
)
# Vendor SDK clients litellm's provider code builds, and the variables each one
# reads for its host when litellm hands it none: openai's OpenAI() reads
# OPENAI_BASE_URL and AzureOpenAI() AZURE_OPENAI_ENDPOINT; databricks-sdk's
# clients read Config.host, DATABRICKS_HOST (and the operator's config file).
_SDK_CLIENT_HOSTS: Dict[str, tuple] = {
    "OpenAI": ("OPENAI_BASE_URL",),
    "AsyncOpenAI": ("OPENAI_BASE_URL",),
    "AzureOpenAI": ("AZURE_OPENAI_ENDPOINT",),
    "AsyncAzureOpenAI": ("AZURE_OPENAI_ENDPOINT",),
    "WorkspaceClient": ("DATABRICKS_HOST",),
    "AccountClient": ("DATABRICKS_HOST",),
}
_CLIENT = re.compile(r"\b(" + "|".join(sorted(_SDK_CLIENT_HOSTS, key=len, reverse=True)) + r")\(")


def _litellm_root() -> Path:
    spec = importlib.util.find_spec("litellm")
    if spec is None or not spec.submodule_search_locations:
        pytest.skip("litellm not installed")
    return Path(list(spec.submodule_search_locations)[0])


def _sdk_clients(root: Path) -> Dict[str, str]:
    """Each provider code file that builds a vendor SDK client, with the client."""
    found: Dict[str, str] = {}
    for path in sorted(root.rglob("*.py")):
        relative = path.relative_to(root).as_posix()
        if relative.startswith(_NOT_PROVIDER_CODE):
            continue
        for match in _CLIENT.finditer(path.read_text(encoding="utf-8", errors="replace")):
            found.setdefault(relative, match.group(1))
    return found


def _unpinned(root: Path, routes: Mapping[str, Any]) -> Dict[str, str]:
    """The SDK clients whose host the operator's key could follow to a project's.

    A client is covered when every variable it reads for its host is an endpoint
    of a group that lists FLUID_LLM_API_KEY (a project file may set it only next
    to a key of its own), or when its litellm provider is pinned in *routes*,
    which forge checks before every call.
    """
    llm_paired = {
        name
        for group in ENDPOINT_CREDENTIAL_GROUPS
        if "FLUID_LLM_API_KEY" in group.credentials
        for name in group.endpoints
    }
    unpinned: Dict[str, str] = {}
    for relative, client in _sdk_clients(root).items():
        hosts = set(_SDK_CLIENT_HOSTS[client])
        if hosts <= llm_paired:
            continue
        parts = relative.split("/")
        route = routes.get(parts[1]) if parts[0] == "llms" and len(parts) > 2 else None
        if route is not None and hosts <= set(route.hosts):
            continue
        unpinned[relative] = client
    return unpinned


def test_every_litellm_route_whose_host_an_sdk_chooses_is_pinned() -> None:
    root = _litellm_root()

    clients = _sdk_clients(root)

    assert any(
        c == "WorkspaceClient" for c in clients.values()
    ), "the scan found no databricks-sdk client in litellm; is the pattern stale?"
    assert _unpinned(root, LITELLM_SDK_HOST_ROUTES) == {}, (
        "litellm builds a vendor SDK client that picks its own host, and no group "
        "pairs that host with FLUID_LLM_API_KEY: add its provider to "
        "LITELLM_SDK_HOST_ROUTES (credentials/litellm_endpoints.py) after reading "
        "where it sends the key"
    )


def test_the_classification_names_a_route_left_unpinned() -> None:
    root = _litellm_root()

    unpinned = _unpinned(root, {})

    assert any(path.startswith("llms/databricks/") for path in unpinned)


def test_each_pinned_route_names_variables_forge_classifies() -> None:
    endpoints = {name for group in ENDPOINT_CREDENTIAL_GROUPS for name in group.endpoints}
    for provider, route in LITELLM_SDK_HOST_ROUTES.items():
        assert route.base in LITELLM_ENDPOINT_NAMES, provider
        assert route.hosts and set(route.hosts) <= endpoints, provider


def test_the_databricks_route_names_the_variable_the_sdk_reads_for_its_host() -> None:
    config = pytest.importorskip("databricks.sdk.config")

    read = {a.env for a in config.Config.attributes() if a.name == "host" and a.env}

    assert read and read <= set(LITELLM_SDK_HOST_ROUTES["databricks"].hosts)
