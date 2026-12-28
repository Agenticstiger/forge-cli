### Fixed

- **A generated dbt model on Databricks takes the table name that its binding declares.** dbt names
  a table after its model, and forge names the model after the expose. Where
  `binding.location.table` had another name, or the expose had a `contract.version`, dbt built a
  second table beside the one with the grants and tags. The model now has the declared table as
  its `alias`. The catalog and schema stay those of the dbt profile, or of the Databricks job. The
  generated profile names those of the first Databricks expose in the contract, unless
  `execution.runtime.resources` of the build names them.
  Some tables get a warning and no alias, so the model keeps its own name: a name that is not
  plain, such as one with `{{ env.NAME }}`, a name that another expose, model, seed or snapshot
  of the project uses, a table name that another Databricks expose has in another catalog or
  schema, a table in another catalog or schema than the profile names, and a table of a build
  whose models are not named after its exposes, such as a dimensional or Data Vault layout. A
  table that is named like its expose, without a version, needs no alias, so it gets no warning.

### Upgrade notes

- For a dbt build on Databricks whose table has another name than its expose, or whose expose has a
  `contract.version`: save your own changes to the dbt project, run
  `fluid generate transformation --overwrite` and build. Unless a warning names the table, dbt then
  builds it under its declared name, in the catalog and schema of the profile or the job. An
  incremental model starts there with an empty table, and a full refresh brings back only what the
  sources still hold: copy the rows of the old table first if you need them. Drop the old table
  when the declared one has the rows and nothing reads the old one.
