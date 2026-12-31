### Security

- **The page of `fluid plan --html` shows no password of the contract.** It printed the steps
  of the plan as they were, so a password written into the contract stood in it, for example
  in `source.connection.password`, in Debezium's `extra_config`, in `sink_connector_config`
  or in a `sasl.jaas.config` line of `binding.properties`. It now shows `***REDACTED***` in
  place of such a value and keeps a `{{ env.NAME }}` placeholder. `fluid viz-plan` writes the
  same page. `plan.json` and the bundle keep the contract as written, because `fluid apply`
  needs it. This holds for every `fluidVersion`.

### Changed

- **`fluid validate` names a column type that DuckDB has none of, on a local file, for a
  contract of the FLUID 0.8.0 preview.** A type such as `bananas` passed with advice, and a
  DuckDB load then stopped with "source schema drift detected". The message now reads as it
  does for the clouds. A type that DuckDB knows passes, and `--spec-only` accepts any type, as
  the specification does.

### Upgrade notes

- A page that `fluid plan --html` or `fluid viz-plan` wrote before may hold a password. Delete
  it, and change the password if the page was passed on.
- A password belongs in `secretRef`, not in the contract. A source connection takes one. In
  `sink_connector_config`, write `{{ env.NAME }}` instead and list `NAME` in
  `FLUID_ACQUISITION_SECRET_REF_ALLOWLIST` where `fluid apply` runs. The entry then holds for
  every host, because Forge does not read the host inside a JDBC address.
- **Breaking: in a contract of the FLUID 0.8.0 preview, `fluid validate` fails on a local
  column type that DuckDB has none of.** Declare a type such as `string`, `integer`,
  `decimal(12,2)` or `timestamp`.
