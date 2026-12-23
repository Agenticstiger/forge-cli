### Fixed

- **`fluid import --dir` no longer writes a contract that `fluid validate` refuses.** For a dbt
  project with no `target/manifest.json` it guessed columns from the SQL, gave them the type
  `unknown`, kept at most five models, and ended with "Migration Complete!". It now writes
  nothing, exits 1 and names the next step: `dbt parse`, then `fluid import dbt <project>`. The
  Terraform and SQL scans check what they generate before they write it, and give BigQuery and
  Snowflake tables a `binding.format` that exists.

### Upgrade notes

- `fluid import --dir` on a dbt project with no `target/manifest.json` exited 0 and now exits 1.
  Run `dbt parse` in the project first; it needs no connection to the warehouse.
- `fluid import --dir --provider databricks` on Terraform or SQL files exited 0 with a contract
  that did not validate, and now exits 1 and says why: a Databricks table needs a catalog, a
  schema and columns, which those files do not give.
