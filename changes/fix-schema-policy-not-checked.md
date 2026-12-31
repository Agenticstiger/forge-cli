### Changed

- **A build that cannot keep `schemaPolicy` says so.** Only a DuckDB build compares the columns
  of its source with the contract before it writes. With `engine: dlt`, `airbyte`, `meltano`,
  `debezium` or `kafka-connect`, a contract with `schemaPolicy: strict` or `discover_and_freeze`,
  or with `fail` in `evolutionOverrides`, took a new column in and ended with success. The run
  now prints that the rule is not checked. It does not stop.
