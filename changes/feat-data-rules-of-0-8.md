### Added

- **A FLUID 0.8.0 contract has rules about data again, in the first extension of Forge.**
  `io.github.agenticstiger.forge.data-rules` holds what FLUID 0.7.7 had: quality rules of type
  `condition`, `contract.invariants`, the `lifecycle` of an entity, `minChildren` of a
  relationship, and `identifierFormat` and `sharedAttribute` of a column. `fluid validate`,
  `plan`, `apply`, `test` and `generate` read them as they read those of 0.7.7, and a finding
  names the place in your file.

  ```yaml
  fluidVersion: 0.8.0-preview.1
  exposes:
    - exposeId: sales
      contract:
        schema:
          - name: sale_id
            type: string
            extensions:
              io.github.agenticstiger.forge.data-rules:
                identifierFormat: [{prefixes: ["SA-"], mask: "9999"}]
          - {name: amount, type: integer}
      extensions:
        io.github.agenticstiger.forge.data-rules:
          invariants:
            - {id: amount_positive, check: amount > 0}
          conditions:
            - {id: amount_known, type: condition, severity: error, check: amount IS NOT NULL}
  ```

  `lifecycle` and `minChildren` stand in the same extension of the output, by the name of the
  entity or relationship. `plan.json`, bundles, digests and what `fluid publish` sends to the
  Command Center hold the contract as you wrote it. Exports, catalog entries and the page of a
  plan leave the extension out. An extension that Forge cannot read is refused
  (`contract_extension_not_read`), never passed over. An entry of `environments` changes where
  an output is, not its rules: it cannot hold this extension. An overlay file still can.

- **A 0.8.0 contract that writes one of these parts at its place of 0.7.7 is told where it
  stands now**, as a JSON Pointer.

- **`fluid diff --baseline` grades a change of these rules as it grades the same change in
  0.7.7**, and names the place in the extension. A move of a contract from 0.7.7 to the
  extension removes no rule.

- **`fluid_build.api` reads the extensions of Forge** (API 1.6): `expand_extensions`,
  `written_contract`, `written_path`, `forge_extensions` and `ExtensionNotRead`.
  `compile_rules` and `judge_rules` of `fluid_build.fluid_sql` read the extension of the
  contract you give them, and raise `ExtensionNotRead` where they cannot.

- **A name that looks like an extension of Forge and is none gets a warning**, in
  `fluid validate` and in every command that acts on the contract, such as
  `io.github.agenticstiger.forge.data-rule`.

### Upgrade notes

- A 0.8.0 contract may now list `io.github.agenticstiger.forge.data-rules` in
  `requiredExtensions`. Versions before this one refuse such a contract.
