# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Core interface for the modular IaC emitter framework."""

from __future__ import annotations

from typing import Any, Callable, Dict, Iterable, List, Mapping, Protocol, Tuple

from .importer import ImportBlock


class UnsupportedBindingError(ValueError):
    """An ``exposes[].binding`` asks for something this plugin cannot emit.

    Raised by a provider emitter instead of silently substituting a
    different resource kind. Substitution is the worst failure mode
    available: ``format: iceberg`` on Snowflake used to emit a plain
    ``snowflake_table``, so ``tofu apply`` reported ``+1`` success while
    ``INFORMATION_SCHEMA.TABLES.IS_ICEBERG`` said ``NO`` — the operator had
    no signal at all that the declared format was dropped.

    ``kind`` is a stable, greppable tag (same discipline as
    :class:`~fluid_build.iac.packaging.PackagingError`); ``remediation``
    lists the concrete next steps the CLI renders.
    """

    def __init__(self, kind: str, message: str, remediation: Tuple[str, ...] = ()):
        super().__init__(message)
        self.kind = kind
        self.remediation = remediation


class IacProviderPlugin(Protocol):
    """One plugin per cloud — the unit of modularity.

    Two ways to plug in a cloud, both with **no edits to the framework core**:

    * In-tree: add a module under ``iac/providers/`` and
      ``register_builtin_iac_plugin`` it in ``iac/__init__.py`` (by module and class
      name: the module is imported when the plugin is first read).
    * Out-of-tree (pip-installed): ship an entry-point under
      ``fluid_build.iac_providers``. ``registry.get_iac_plugin`` loads it by
      name the first time a contract's platform needs it (never at import),
      through the unified plugin manager's allow/block policy, the
      ``requires_cli`` gate and the reserved built-in names.

    This mirrors dbt's per-platform adapter pattern (``dbt-bigquery``,
    ``dbt-snowflake``), which scales that way to 40+ adapters.

    Beyond the members below, the engine reads optional capabilities with
    ``getattr``; a plugin defines only the ones it needs:

    * ``credential_env_prefixes``: the variable families its provider reads
      (``("AWS_",)``). ``tofu`` runs with an allowlisted environment
      (``iac/credentials.py``): the basics, OpenTofu's settings,
      ``credential_env_vars`` and these prefixes. Anything else a provider
      reads never reaches it, so a plugin declares every variable it needs.
    * ``provider_block_for(contract)``: the ``provider {}`` settings when they
      depend on the contract, in place of :meth:`provider_block`.
    * ``dependency_lock``: a file name under ``iac/providers/locks/``, the
      committed ``.terraform.lock.hcl`` written next to each module before
      ``tofu init``.
    * ``strict_adoption``: ``True`` when the provider replaces an object it
      creates over, so an import that fails for any reason but "no such
      object" must stop the apply (:meth:`discover_imports`).
    * ``imports_by_name(contract, in_state, say=...)``: the imports of objects whose ids
      only the cloud gives, found in the live cloud by the names the module gives them (a
      Databricks job or alert). Asked once before the plan, with the addresses the state
      holds, which are not looked for. Raises :class:`UnsupportedBindingError` when a name
      does not say which object, before anything is imported. Optional; unlike
      :meth:`discover_imports` it reads the cloud.
    * ``adoptable_tables(contract)``: ``{address: name}`` of every table (or other
      object) the contract names, for a plugin whose imports carry
      ``ImportBlock.table``: such a table is taken over only on
      ``--adopt-tables`` (``iac/adoption.py``), and a run with the flag that
      found no import for one of them is refused (``table_adoption_hint`` says
      why). A plugin without it adopts what it finds, as before.
    * ``table_made_by_forge(values, contract)``: whether a found table (its values in
      state) carries the marker forge's module sets on create together with this
      contract's exact product id; such a table is this product's own, re-attached as
      before without ``--adopt-tables``. A table with no product id is not. Without the
      capability every found table needs the flag.
    * ``table_marked_for(values)``: the product a found table's marker names, so the
      refusal can say whose it is (``Foreign.owners``). Optional.
    * ``import_is_absent(block, output)``: whether the output of a failed ``tofu import``
      of a table (``ImportBlock.table``) says that no such object exists, for a provider
      that does not say it in OpenTofu's words; ``--adopt-tables`` makes a look-up refuse
      any other failure. Optional.
    * ``table_names_no_product(values)``: whether a found table carries that marker but
      names no product (made before forge recorded the id), so the refusal names the
      one-time remedy of recording it. Optional.
    * ``update_hold(change, declared)``: a ``TableHold`` (``iac/table_hold.py``) for a
      resource the saved plan updates in place that the run must leave as it is (a live
      Iceberg table on AWS), whatever brought it into the plan: ``change`` is its
      ``tofu show -json`` resource change, ``declared`` its body in the module. The engine
      plans it again with the hold's attributes in ``ignore_changes`` and refuses a plan
      that still updates it, unless ``--allow-iceberg-update``. ``None`` (or no
      capability) lets the plan update it.
    * ``unwritten_parameters(plan)``: ``{address: TableHold}`` for each table whose
      in-place update in the saved plan (``tofu show -json``) would remove live settings
      the module does not write; ``attributes`` are the ``ignore_changes`` entries that
      keep them, ``drift`` their names. Every command that plans makes the plan again with
      those entries (``cli/_apply_kept_parameters.py``), and refuses one that still
      removes any.
    * ``dropped_projections(plan, declared)``: ``{address: TableHold}`` for each table
      whose partition keys the saved plan drops while a live partition projection stays;
      ``attributes`` are the ``ignore_changes`` entries that replace ``parameters`` so that
      the plan made again removes only the projection (``drift`` names it), empty where the
      projection is someone else's and stays (``cli/_apply_dropped_projection.py``).
    * ``replaced_layouts(plan, contract)``: a ``table_layout.ReplacedLayout`` for each live table the
      saved plan deletes and makes again for its layout. The data-loss gate says of each why,
      what goes with it and how to keep it (``cli/_apply_table_layout.py``).
    * ``known_layouts(plan, contract)``: ``{address: table_layout.KnownLayout}`` of the live
      tables of this product among them that have the declared layout, name and location, where
      the plan creates the trigger: only the state's record is missing. Every command that plans makes the plan
      again without the reference to that trigger, and goes on only where
      ``unkept_layouts(plan, known)`` names none of them.
    * ``unowned_table_writes(contract, read_plan)``: for each table the module only looks up
      that is not this product's and that the saved plan would start or change to govern, its
      name (``table``), the product its marker names (``owner``) and the addresses written
      (``writes``). Any stops a run without ``--adopt-tables``
      (``cli/_apply_maintained_tables.py``). ``read_plan()`` returns ``tofu show -json`` of
      the plan, ``None`` when it cannot be read, which the hook refuses.
    * ``without_lookups(contract, state, candidates)``: the addresses of ``state`` without the
      ``data.`` ones that exist only to look up what the module does not manage, and the
      container types such a state says nothing of, for the packaging ownership guard.
      ``candidates`` are the addresses :meth:`discover_imports` offers.
    * ``says_forgotten``: ``True`` to have every run that plans name the addresses its plan
      takes out of the state for the plugin's ``emit_removed``.
    * ``same_objects(plan)`` and ``same_object_types``: what must become of each resource of
      those types that the state holds at an address the module does not declare
      (:class:`~fluid_build.iac.same_objects.SameObjects`), so that none is destroyed while
      another address declares its live object. Every command that plans makes the plan again
      to follow it (``cli/_apply_same_objects.py``), and refuses one that does not, or where
      it cannot be decided.
    * ``held_elsewhere(block, resources)``: does the state (``tofu show -json``'s
      ``resources``) hold the object of the import ``block`` at another address? It is then
      not imported a second time: the plan moves it, by ``same_objects``.
    * ``standalone_forgotten(contract)``: addresses that an earlier module gave to one of
      several objects, which one only the state knows. ``fluid generate iac`` writes a
      ``removed`` block with ``destroy = false`` for each, since a plain ``tofu apply`` of the
      module would destroy what the state holds there. ``fluid apply`` moves it instead.
    * ``emit_refusals(contract)``: the :class:`UnsupportedBindingError` s that ``emit``
      would raise for ``contract``, as a list (empty when none), without reaching any
      network or credential. ``fluid plan`` asks for it (through ``emit_module``'s
      ``offline`` option) so it can refuse what ``fluid apply`` refuses before a plan.json
      is written; a plugin whose ``emit`` is pure needs none, since the plan builds the
      module with ``build_module`` instead. List first the refusals that hold whatever
      the environment is, and last the ones that name ``environment_refusals``, so the
      first one raised is the one that cannot be fixed by setting a variable.
    * ``environment_refusals``: ``{kind: "<what the operator must set>"}`` for the refusal
      kinds that depend on the environment alone (a warehouse id, an operator allowlist).
      The plan warns, "apply refuses unless <text>", instead of failing: the plan and the
      apply may run with different variables. Optional.
    * ``check_host(module, platform)``: raises :class:`UnsupportedBindingError` when the
      ``tofu`` build on this machine would apply ``module`` (the emitted module's text)
      wrongly. ``platform()`` reads that binary's platform (``linux_amd64``) and costs a
      subprocess, so a plugin calls it only when its module depends on the build. The engine
      runs it after the module is written and before ``tofu init``, for a plan, an apply and
      an apply of a saved plan.
    * ``check_session(contract, env)``: raises :class:`UnsupportedBindingError` when an account
      the contract names is not the one the provider is given in ``env`` (``tofu``'s
      environment) or its profile, and returns the declared accounts it could not compare
      (each with a ``label`` and a ``reason``; none when all were compared). The engine runs it
      after the module is written and before ``tofu init``, for a plan, an apply, its dry run, an
      apply of a saved plan and the apply after a build, and says what was not compared in one
      line. The plan's own checks (a data source's postconditions) cover what ``tofu`` can read.
    * ``review_table_adoption(change, declared)``: ``(differences, updates)`` of
      one table the saved plan imports (a ``tofu show -json`` resource change,
      and the table's body in the module); any difference refuses the run.
    * ``adoption_refusal(blocks, unnamed, contract, owners)``: ``(error, remediation)``, the
      words of the refusal for found tables that were not made for this product, when the
      plugin has words of its own: ``blocks`` are their import blocks, ``unnamed`` the names
      among them that ``table_names_no_product`` marks, ``owners`` the product another marker
      names, by address. The engine's own words name Glue tables, and are the fallback.
      Optional.
    * ``adoption_noun``, ``replace_consequence`` and ``adoption_mismatch_remediation``: what the
      plugin calls what it adopts (``table`` unless it says), what replacing an adopted object
      costs (the engine's sentence is written for Glue tables), and the way on when the saved plan
      would replace it. Optional.
    * ``plan_data_changes(plan)``: what the saved plan's in-place updates do to
      existing data (``tofu show -json``), one line each; any line needs
      ``--allow-data-loss``, as a destroy does. It raises
      :class:`UnsupportedBindingError` for an update the provider cannot apply,
      which stops the apply whatever the flags. A plugin whose new resources can
      delete data sets ``plan_data_changes_on_add``: ``True`` to be called for a plan
      that only adds too, or a callable of the contract that says whether that
      contract's plans are read at all (a raise reads them).
    * ``contract_data_changes(plan, contract, after_build=...)``: more such lines, for what
      the plan alone does not show. ``after_build`` is true for the apply that follows a build
      in the same run. Optional.
    * ``plan_changes_refused_now(plan)``: the changes ``plan_data_changes`` leaves out because
      the cloud refuses them as it is now, one line each. They count for a saved plan, which is
      applied later. Optional.
    * ``plan_policy_removals(plan, contract)``: the row access and masking policies the
      saved plan (``tofu show -json``) takes off a table that stays, which ``contract``
      does not declare, one line each naming the table and the policy as printed text;
      any line stops the apply unless ``--allow-policy-removal``
      (``cli/_apply_policy_removal.py``). A plugin without it plans as before.
    * ``plan_unbuilt_columns(plan, contract)``: ``(lines, protected)``, the columns
      ``contract`` declares that a table does not have and something the saved plan creates
      or attaches reads, one line each naming the table, the column and what reads it, and the
      tables that exist and that the plan puts a mask or a row filter back on. A line stops the
      apply, whatever its flags, unless a table is protected by it or a build ran just before
      (``cli/_apply_new_columns.py``). A plugin without it plans as before.
    * ``explain_plan_failure(output, contract, state)``: an
      :class:`UnsupportedBindingError` naming the fix for a failed ``tofu``
      run, or ``None``.
    * ``apply_failure_hints(address, detail)``: suggestions for a ``tofu apply``
      that failed on the resource at ``address``, added ahead of the engine's own
      ``tofu state list`` hint; ``[]`` when the plugin has none. A method that also
      takes the keyword ``diagnostics`` gets every diagnostic of the failure
      (``address``, ``summary`` and ``detail`` each), to give each failed object its
      own hint.
    * ``refreshed_notices(contract, read_prior)``: notes on what the saved plan found in
      the cloud and the module leaves as it is, printed after the plan, never gated.
      ``read_prior()`` returns the plan's refreshed state (``tofu show -json``); a plugin
      calls it only when it needs it.
    * ``recorded_regions(state)``: the regions the state's resources live in,
      so an apply pinned to another region is refused, not re-created there.
    * ``suppressed_drift(contract, prior_state)``: drift the module hides with
      ``ignore_changes``, reported, never gated.
    * ``reconcile_state(module, state)``: patches the written module against
      the current state before the plan.
    * ``catalog_move_spec()``: the ``CatalogMoveSpec`` of an out-of-tree cloud
      whose emitter moved its catalog resources (``iac/catalog_moves.py``).
    * ``prepare_destroys(contract, destroyed, say, dry_run)``: before ``tofu
      apply``, clears what the plugin made outside OpenTofu in the resources the
      saved plan only deletes (``destroyed``: ``{address, type, before}`` each),
      so the cloud does not refuse their destroy.
    * ``unblock_destroys(contract, blocked, say)``: after an apply that failed
      at destroying ``blocked`` (some of those), clears what the apply's own
      destroys freed, and returns the addresses it cleared; the engine plans and
      applies those destroys again only when they are every resource that failed.
    """

    #: Short cloud name, e.g. "gcp" / "aws" / "snowflake".
    name: str
    #: OpenTofu ``required_providers`` entry for this cloud's provider(s).
    required_providers: Dict[str, Dict[str, str]]
    #: Environment variables this cloud's OpenTofu provider authenticates with. Each
    #: reaches ``tofu``; whole families go in ``credential_env_prefixes``.
    credential_env_vars: Tuple[str, ...]

    def emit(
        self, contract: Mapping[str, Any], actions: Iterable[Mapping[str, Any]] = ()
    ) -> Dict[str, Any]:
        """Translate a FLUID contract into this cloud's OpenTofu
        ``resource`` sub-tree — ``{<resource_type>: {<name>: <body>}}``.

        ``actions`` is the native ``provider.plan()`` output for the same
        contract. The emitter derives the declarative data-plane from the
        contract's ``exposes[]`` directly, and the schedule / orchestration
        resources from the planner's already-interpreted action ``op``\\ s —
        so it never has to re-interpret the loose ``execution.trigger``
        surface. When ``actions`` is empty the data-plane is still emitted.

        A pure function of its inputs: no credentials, no network. The
        emitted fragment carries no secrets — credentials reach ``tofu``
        via the child-process environment, never the ``.tf.json`` file.
        """
        ...

    def emit_data(
        self, contract: Mapping[str, Any], actions: Iterable[Mapping[str, Any]] = ()
    ) -> Dict[str, Any]:
        """Translate a contract into this cloud's OpenTofu ``data`` sub-tree.

        Most plugins return ``{}`` — their output is all ``resource``
        blocks. The AWS plugin uses this for ``data.archive_file``, which
        zips inline Lambda source so a function ships without a separate
        packaging step; the Databricks plugin for ``data.databricks_catalog``,
        the catalog it references and never creates. Same purity contract as
        :meth:`emit`.
        """
        ...

    def emit_removed(
        self, contract: Mapping[str, Any], actions: Iterable[Mapping[str, Any]] = ()
    ) -> List[str]:
        """Optional. The resource addresses (``<type>.<name>``) a state from an earlier version
        of this plugin may hold and the module no longer declares, for the module to forget
        without destroying anything (a ``removed`` block with ``destroy = false``).

        A plugin without it forgets none. Derive the list from the contract alone, by the
        rules :meth:`emit` uses, and never list an address :meth:`emit` writes: OpenTofu
        rejects a ``removed`` block for an address still in the configuration. The module
        omits the section when the list is empty.
        """
        ...

    def emit_moved(
        self, contract: Mapping[str, Any], actions: Iterable[Mapping[str, Any]] = ()
    ) -> List[Tuple[str, str]]:
        """Optional. The ``(from, to)`` addresses (``<type>.<name>``) of resources an earlier
        version of this plugin gave another name, for the module's ``moved`` blocks: a state
        that holds the first keeps its object under the second.

        A plugin without it renamed none. List a pair only where the first address stood for
        one resource, and never one :meth:`emit` writes: OpenTofu rejects a move from an
        address still in the configuration, and two moves to one address.
        """
        ...

    def refreshed_notices(
        self,
        contract: Mapping[str, Any],
        read_prior: Callable[[], List[Mapping[str, Any]]],
    ) -> List[str]:
        """Optional. Notes on what the saved plan found in the cloud and the module leaves as
        it is, such as a Snowflake table a build made transient. The engine prints them after
        the plan and never fails a run on them. A plugin without it says nothing; one with it
        calls ``read_prior`` only when the contract needs the plan's refreshed state, and
        returns ``[]`` when that state is missing or not what it emitted."""
        ...

    def credential_env(self, env: Mapping[str, str]) -> Dict[str, str]:
        """Return extra environment variables to overlay onto the ``tofu``
        child process so this cloud's provider self-configures.

        ``env`` is the prospective child environment (``os.environ`` plus
        any prior overlay). Most plugins return ``{}`` — their OpenTofu
        provider reads its standard variables (``AWS_*``, ``GOOGLE_*``)
        directly. The Snowflake plugin bridges forge-cli's canonical
        single ``SNOWFLAKE_ACCOUNT`` to the ``snowflakedb/snowflake``
        provider's ``SNOWFLAKE_ORGANIZATION_NAME`` / ``SNOWFLAKE_ACCOUNT_NAME``.

        This only renames or derives values the operator already supplied
        in ``env`` — it never introduces a secret that was not already
        present, so the emitted ``.tf.json`` stays credential-free.
        """
        ...

    def discover_imports(
        self, contract: Mapping[str, Any], actions: Iterable[Mapping[str, Any]] = ()
    ) -> List[ImportBlock]:
        """Return brownfield ``tofu import`` candidates for this contract.

        Each :class:`~fluid_build.iac.importer.ImportBlock` pairs a resource
        address this plugin's :meth:`emit` would produce with the provider-
        specific ``tofu import`` identifier of the *potentially* pre-existing
        cloud object. The apply engine attempts ``tofu import`` for each —
        adopting the ones that exist into state, ignoring the rest — so
        ``tofu apply`` reconciles brownfield infrastructure instead of
        failing with "already exists".

        Candidates need not all exist: non-existent ones are skipped. Any
        other import failure is skipped too, unless the plugin sets
        ``strict_adoption``, which makes it stop the apply. A plugin with no
        brownfield support returns ``[]``.
        """
        ...

    def provider_block(self) -> Dict[str, Any]:
        """Return the ``provider {}`` sub-tree for this cloud, or ``{}``.

        The settings themselves, e.g. ``{"preview_features_enabled": [...]}``;
        :func:`~fluid_build.iac.module.build_module` keys them by the plugin's
        ``name``. Most plugins return ``{}`` — their provider self-configures
        from the environment and needs no static block. When a block is returned it carries only
        non-secret settings (feature flags, never credentials), so the
        emitted ``.tf.json`` stays credential-free.
        """
        ...
