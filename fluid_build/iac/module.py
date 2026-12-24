# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Provider-agnostic assembly of a complete OpenTofu ``.tf.json`` module.

A plugin's ``emit`` returns only its ``resource`` sub-tree; this module
wraps it in the central ``terraform {}`` block (with an optional remote
``backend``), folds in any brownfield ``import {}`` blocks, and renders
canonical, byte-stable JSON. A ``provider {}`` block is emitted only when a
plugin needs static, non-secret configuration (e.g. the Snowflake provider's
``preview_features_enabled``); credentials are never emitted — providers
read those from the environment, keeping the artifact secret-free.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Tuple, Union

from .base import IacProviderPlugin
from .importer import ImportBlock, import_section
from .naming import TofuExpr

#: Where the committed OpenTofu dependency locks live (shipped as package data).
_LOCKS_DIR = Path(__file__).parent / "providers" / "locks"

#: The file ``tofu init`` reads and verifies provider packages against.
LOCK_FILE_NAME = ".terraform.lock.hcl"

#: The file a workdir holds its module in, the one ``tofu`` reads there.
MODULE_FILE_NAME = "main.tf.json"
from .versions import REQUIRED_TOFU_VERSION


def assemble_tofu_document(
    *,
    required_providers: Dict[str, Dict[str, str]],
    resources: Dict[str, Any],
    data: Optional[Dict[str, Any]] = None,
    backend: Optional[Dict[str, Any]] = None,
    imports: Optional[List[ImportBlock]] = None,
    provider: Optional[Dict[str, Any]] = None,
    encryption: Optional[Dict[str, Any]] = None,
    variables: Optional[Dict[str, Any]] = None,
    removed: Optional[Iterable[str]] = None,
    moved: Optional[Iterable[Tuple[str, str]]] = None,
) -> Dict[str, Any]:
    """Assemble a full ``.tf.json`` document from a plugin's sub-trees.

    ``data`` is an optional ``data`` sub-tree (e.g. ``archive_file`` —
    see ``IacProviderPlugin.emit_data``); ``backend`` is an optional
    ``terraform.backend`` block for remote state (see ``iac.backend``);
    ``imports`` are optional brownfield ``import {}`` blocks (see
    ``iac.importer``); ``provider`` is the optional ``provider`` sub-tree —
    static, non-secret settings keyed by provider local name (see
    ``IacProviderPlugin.provider_block``); ``encryption`` is the optional
    ``terraform.encryption`` block and ``variables`` the ``variable`` blocks it
    reads (see ``iac.encryption``). ``removed`` are resource addresses the module forgets
    without destroying (``removed { from = <address> lifecycle { destroy = false } }``; see
    ``IacProviderPlugin.emit_removed``), and ``moved`` the ``(from, to)`` addresses of
    resources that have a new name (``moved`` blocks; ``IacProviderPlugin.emit_moved``):
    written sorted, and each key is left out when there are none.
    """
    terraform_block: Dict[str, Any] = {
        "required_version": REQUIRED_TOFU_VERSION,
        "required_providers": required_providers,
    }
    if backend is not None:
        terraform_block["backend"] = backend
    if encryption:
        terraform_block["encryption"] = encryption
    document: Dict[str, Any] = {"terraform": terraform_block}
    if variables:
        document["variable"] = variables
    # OpenTofu rejects an empty ``"resource": {}`` object ("at least one
    # object property is required") — omit the key entirely when the
    # contract produced no resources, leaving a valid, empty module.
    if resources:
        document["resource"] = resources
    if provider:
        document["provider"] = provider
    if data:
        document["data"] = data
    if imports:
        document.update(import_section(imports))
    if removed:
        document["removed"] = [
            {"from": address, "lifecycle": {"destroy": False}} for address in sorted(set(removed))
        ]
    if moved:
        document["moved"] = [{"from": old, "to": new} for old, new in sorted(set(moved))]
    return document


def _escape_tofu_literals(obj: Any) -> Any:
    """Neutralise OpenTofu interpolation in every contract-derived string.

    OpenTofu parses ``${...}`` / ``%{...}`` sequences inside ``.tf.json``
    string values as template expressions — and ``${file(...)}`` reads the
    apply host's filesystem. Every string the emitter produced from contract
    content is escaped here (``${`` → ``$${``, ``%{`` → ``%%{`` — OpenTofu's
    literal-escape), so a malicious contract cannot smuggle an interpolation
    into the emitted module. ``TofuExpr`` values are the emitter's own
    deliberate resource cross-references and pass through unescaped.
    """
    if isinstance(obj, TofuExpr):
        return str(obj)
    if isinstance(obj, str):
        return obj.replace("${", "$${").replace("%{", "%%{")
    if isinstance(obj, Mapping):
        # A mapping key is a string expression too (the HCL JSON syntax evaluates a property
        # name), so a key that came from contract text is escaped like a value.
        return {
            (_escape_tofu_literals(k) if isinstance(k, str) else k): _escape_tofu_literals(v)
            for k, v in obj.items()
        }
    if isinstance(obj, (list, tuple)):
        return [_escape_tofu_literals(v) for v in obj]
    return obj


def render_tofu_json(document: Mapping[str, Any]) -> str:
    """Serialize a document to canonical ``.tf.json`` text.

    ``sort_keys`` makes the output byte-stable across runs — reviewable
    diffs and a hashable artifact. Contract-derived strings are escaped
    against OpenTofu interpolation injection first (see
    :func:`_escape_tofu_literals`).
    """
    return json.dumps(_escape_tofu_literals(document), indent=2, sort_keys=True) + "\n"


def provider_config(plugin: IacProviderPlugin, contract: Mapping[str, Any]) -> Dict[str, Any]:
    """The ``provider {}`` settings for ``plugin``, given the contract being compiled.

    ``provider_block`` is static, so a setting that depends on the contract,
    such as the region every AWS binding names, has nowhere to go. A plugin that
    needs one defines ``provider_block_for(contract)``; the rest are unchanged.
    """
    for_contract = getattr(plugin, "provider_block_for", None)
    if callable(for_contract):
        return for_contract(contract)
    return plugin.provider_block()


def required_providers_for(
    plugin: IacProviderPlugin, contract: Mapping[str, Any]
) -> Dict[str, Dict[str, str]]:
    """The ``required_providers`` of ``plugin`` for ``contract``.

    ``required_providers`` is static; a plugin whose providers depend on the contract (the
    ``kafka`` plugin needs the Confluent provider only for a registered subject) defines
    ``required_providers_for(contract)``, so a module downloads only what it uses.
    """
    for_contract = getattr(plugin, "required_providers_for", None)
    if callable(for_contract):
        return for_contract(contract)
    return plugin.required_providers


def plugin_removed(
    plugin: IacProviderPlugin, contract: Mapping[str, Any], actions: Iterable[Mapping[str, Any]]
) -> List[str]:
    """The addresses ``plugin`` asks the module to forget (its optional ``emit_removed``), ``[]``
    for a plugin without the hook."""
    hook = getattr(plugin, "emit_removed", None)
    return list(hook(contract, actions)) if callable(hook) else []


def plugin_moved(
    plugin: IacProviderPlugin, contract: Mapping[str, Any], actions: Iterable[Mapping[str, Any]]
) -> List[Tuple[str, str]]:
    """The ``(from, to)`` addresses of the resources ``plugin`` renamed (its optional
    ``emit_moved``), ``[]`` for a plugin without the hook."""
    hook = getattr(plugin, "emit_moved", None)
    return list(hook(contract, actions)) if callable(hook) else []


def build_module(
    plugin: IacProviderPlugin,
    contract: Mapping[str, Any],
    *,
    actions: Iterable[Mapping[str, Any]] = (),
    backend: Optional[Dict[str, Any]] = None,
    imports: Optional[List[ImportBlock]] = None,
    encryption: Optional[Dict[str, Any]] = None,
    variables: Optional[Dict[str, Any]] = None,
) -> str:
    """Compile a contract through one plugin into rendered ``.tf.json`` text.

    ``actions`` is the native ``provider.plan()`` output for the contract;
    the plugin uses it to emit the schedule / orchestration resources that
    have no clean declarative form in ``exposes[]`` (see ``iac.base``).
    ``encryption`` and ``variables`` carry the state encryption
    (``iac.encryption``), as :func:`assemble_tofu_document` takes them.
    """
    provider_cfg = provider_config(plugin, contract)
    document = assemble_tofu_document(
        required_providers=required_providers_for(plugin, contract),
        resources=plugin.emit(contract, actions),
        data=plugin.emit_data(contract, actions),
        removed=plugin_removed(plugin, contract, actions),
        moved=plugin_moved(plugin, contract, actions),
        backend=backend,
        imports=imports,
        # `.tf.json` keys the provider block by the provider's local name.
        provider={plugin.name: provider_cfg} if provider_cfg else None,
        encryption=encryption,
        variables=variables,
    )
    return render_tofu_json(document)


def dependency_lock(plugin: IacProviderPlugin) -> Optional[str]:
    """The committed ``.terraform.lock.hcl`` text for ``plugin``, or ``None``.

    A plugin opts in with a ``dependency_lock`` attribute naming a file under
    ``iac/providers/locks/``; the rest ship none and ``tofu init`` records
    whatever it installs, as before. With the lock in place ``tofu init``
    installs exactly the locked version and checks the package against the
    recorded checksums, which matters where the registry has no signing key
    for the provider (Databricks: opentofu/opentofu#4814). OpenTofu's own
    guidance is to commit the lock next to the configuration; forge-cli writes
    the configuration, so it ships the lock.
    """
    name = getattr(plugin, "dependency_lock", None)
    if not name:
        return None
    return (_LOCKS_DIR / name).read_text(encoding="utf-8")


def write_dependency_lock(plugin: IacProviderPlugin, directory: Union[str, Path]) -> None:
    """Write ``plugin``'s committed lock into the module ``directory``, if it has one.

    Written over any lock ``tofu init`` left there: the plugin's version pin
    and its committed lock move together, so the committed file is the record.
    It goes in the folder the caller has just written the module to, reached as
    that write reached it, and a symbolic link at the lock's own name is
    replaced, never written through (``util/own_files``).
    """
    text = dependency_lock(plugin)
    if text is not None:
        from fluid_build.util.own_files import write_text

        write_text(LOCK_FILE_NAME, text, root=directory)


def write_module(path: Union[str, Path], content: Union[str, bytes]) -> None:
    """Write ``content`` as the module at ``path``, a workdir's ``main.tf.json``.

    It goes in the folder its caller made (``fluid apply`` reaches its workdir without
    following a link out of the project first), reached as that caller reached it, and a
    symbolic link at the module's own name is replaced, never written through
    (``util/own_files``), as :func:`write_dependency_lock` writes the lock beside it.
    """
    from fluid_build.util.own_files import write_bytes

    where = Path(path)
    data = content.encode("utf-8") if isinstance(content, str) else content
    write_bytes(where.name, data, root=where.parent)
