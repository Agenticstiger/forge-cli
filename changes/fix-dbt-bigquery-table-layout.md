### Fixed

- **A generated dbt project keeps the partitions, clustering and required columns of your
  BigQuery table.** `fluid apply` creates the table as the contract declares it, but the
  generated models named none of this. At a full build dbt made the table again without
  partitions, so rows that should expire stayed, and with every column optional. If the
  table has a required column, the next `fluid apply` then wanted to replace it and stopped.
  A model that is named like the declared table now names `partition_by`, `cluster_by` and
  the labels of its product. If the table has a required column, the model also gets an
  enforced dbt model contract, as tables with row filters or column restrictions already do.
- **The partition expiry comes back after a dbt build.** The generated project does not name
  it: one project can build in several environments, and dbt would set the same expiry in
  each of them. A full build by dbt leaves the table without one. When
  `fluid apply --mode amend-and-build` or `replace-and-build` runs dbt, it now applies the
  module a second time. This sets the expiry of the contract back on a table that dbt built
  with its partitions.
- **`fluid generate transformation` says when a model does not get the layout.** That is so
  when two exposes declare a table of the same name with different layouts or columns, when
  dbt builds in another project or dataset than the table is in, or when the SQL of the
  model names its own table. A warning then names the exposes.

### Upgrade notes

- **If dbt already rebuilt such a BigQuery table, it may have lost its partitions, and
  `fluid apply` cannot give them back.** Its plan does not show it when the table has no
  required column: look at the table itself. If they are gone, do these steps in this order:
  1. Copy every table that step 3 rebuilds, into a dataset without a default expiry. Look at
     the rows of the copy, and whether it expires. In step 3 dbt deletes a table before it
     builds it again, so a build that fails leaves no table.
  2. Save your own changes, run `fluid generate transformation --overwrite`, and put your
     changes back. If it warns about the model of this table, stop here and solve that
     first. For a model that gets no contract, see below.
  3. Build only the model of that table: `dbt build --select <model>`. Add `--full-refresh`
     if the model is incremental. Without `--select`, `--full-refresh` rebuilds every
     incremental model of the project. dbt builds in the BigQuery project that the project
     was generated for, unless `FLUID_DBT_PROJECT` names another one. Check first that the
     dataset has no default partition expiry of its own.
  4. Run `fluid apply`. It also sets the partition expiry, so rows that are older than the
     retention are deleted then.
  5. Keep the copy until you have checked the new table.

  Rows that your models can no longer produce are then only in the copy. Do not use
  `--allow-data-loss` here: it deletes the rows and does not help.
- If you keep a dbt project that an earlier version generated, `fluid apply` with a build
  can now end with an error after the build, where until now the next `fluid apply`
  stopped. The build has run and nothing is lost by the error. The steps above are the way
  on.
- If you run dbt without `fluid apply`, run `fluid apply` after each full build: it sets the
  partition expiry back. Every run of a model that is a `table` is a full build.
- After you generate again, dbt stops a build when the columns or types of such a model are
  not those of the contract. It says "This model has an enforced contract that failed" and
  lists the columns. Correct the SQL of the model, or the schema in the contract. BigQuery
  also refuses a `NULL` in a required column. An incremental model that sets
  `on_schema_change` itself has to set it to `append_new_columns` or `fail`.
- Some models still get no dbt model contract: every model of the techniques `dimensional`
  and `data_vault_2`, and a model whose table has a nested column, a column name that cannot
  be quoted, or a data rule on a column that the schema does not declare. If such a table
  has a required column, the next `fluid apply` after a full build still stops, and
  generating again does not solve it. `fluid generate transformation` names these models.
- If the environments of one project declare different partitions or clustering, dbt deletes
  the table in the other environments and builds it with the layout of the project. If the
  partitions differ, the next `fluid apply` there stops, because it would have to replace
  the table. Do not use `--allow-data-loss`. Generate a project for each environment.
- `fluid generate transformation` now refuses a BigQuery table that a generated model fills:
  - with `lifecycle.expire: true` and no `binding.location.partitionBy`. Such a table is
    partitioned by the time a row arrives, and dbt cannot keep that. To change it, copy the
    table as in step 1, name a date or timestamp column in `partitionBy`, and generate
    again. Then run `fluid apply --allow-data-loss` once. It deletes the table and makes it
    with the new partitions, so check first that the plan replaces only this table. Then
    build as in step 3, and run `fluid apply`. Rows expire by the date in that column from
    then on, so older rows are deleted at once. `fluid apply` does not check this for a
    project that you generated before.
  - with a partition or cluster column whose name needs quotes, such as `order`. dbt writes
    these names without quotes.
