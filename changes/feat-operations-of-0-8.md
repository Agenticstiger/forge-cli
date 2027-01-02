### Added

- **A FLUID 0.8.0 contract has alerts, Airflow settings, the upkeep of Iceberg tables and
  compute classes again, in two more extensions of Forge.**
  `io.github.agenticstiger.forge.operations` holds `alerts` of the contract,
  `airflow.poolPerOutputTable` of the contract or a build, `airflow.taskRunner` of a build, and
  `icebergMaintenance` of an output. `io.github.agenticstiger.forge.snowflake` holds the
  `computeClass` of a build. Neither has to be listed in `requiredExtensions`.

  ```yaml
  fluidVersion: 0.8.0-preview.1
  orchestration: {engine: airflow}
  extensions:
    io.github.agenticstiger.forge.operations:
      alerts:
        routes: [{name: team, kind: slack, events: [failure]}]
      airflow:
        poolPerOutputTable: true
  builds:
    - id: load
      extensions:
        io.github.agenticstiger.forge.snowflake:
          computeClass: transform-small
  exposes:
    - exposeId: orders
      extensions:
        io.github.agenticstiger.forge.operations:
          icebergMaintenance:
            schedule: "0 3 * * *"
            expireSnapshots: {olderThan: P7D, retainLast: 5}
  ```

  An Airflow setting needs `orchestration.engine` beside it (`execution.orchestration.engine`
  for a build), as in 0.7.7.

- **The containers `athenaWorkgroup`, `emrApplication`, `kmsKey`, `lfTagVocabulary`,
  `mwaaEnvironment` and `schemaRegistry` work in a 0.8.0 contract** where 0.7.7 has them, under
  `packaging.containers`. `mwaaEnvironment: isolated` is refused, as in 0.7.7. A kind whose name is
  nearly one that Forge knows (`Bucket`, `kmskey`, `buckets`) is refused with the right name, by
  `fluid validate` and by the commands that act on the contract. Any other kind that Forge does not
  know gets a warning of them: Forge creates no container of that kind.

- **A 0.8.0 contract that writes one of the other parts at its place of 0.7.7 is told where it
  stands now**, and messages name the place in the extension.

- **`fluid diff --baseline` names a change of a table's upkeep at its place in the extension.**
