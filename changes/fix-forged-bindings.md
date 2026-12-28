### Fixed

- **A dbt project generated for a forged model leaves the source tables alone.** `fluid forge
  data-model from-source` with `--technique data_vault_2` or `dimensional` gave a new table the name
  `hub_...`, `lnk_...`, `sat_...`, `fact_...` or `dim_...` also when a source table had it already.
  `fluid generate transformation` wrote a dbt model of that name into the source's schema or
  dataset, so a `dbt run` or `dbt build` before its SQL was written replaced the source table with
  an empty one. On BigQuery the generated placeholder fails, but dbt drops a view, and a table with
  partitions or clustering, before that. The new table has another name now, in the contract and in
  the dbt project, and the forge says which. See the upgrade notes for who is concerned.
- **A data vault or a dimensional model that `fluid forge data-model from-source` forges has tables
  of its own.** A hub and its satellite were both bound to the source table, and a link and the
  dimensional expose to no table. `fluid validate` refused that for Snowflake and Databricks. For
  BigQuery and Glue it passed, and the hub's key was lost. Each expose names a table now, beside
  the source's: `hub_...`, `lnk_...`, `sat_...`, or the name of the model.
- **The source's database, schema or dataset stays its owner's.** The contract says so with
  `packaging`: they are `shared`, so `fluid apply` looks them up and never creates, changes or
  takes them over. On Databricks, which has no such block, the tables go into a schema of the
  product's own.
- **For BigQuery such a contract names the project and the dataset**, which is what BigQuery reads.
  The tables went into a dataset called `default` before. A `flat` contract from BigQuery still
  names a database and a schema, and the forge says what that means for an apply.
- A forge from Databricks says at its end that you choose where dbt runs, before `fluid validate`
  asks for it.
- A `shared` Snowflake database or schema may have `$` or `-` in its name.

### Upgrade notes

- You are concerned if you forged such a model from Snowflake, BigQuery or another warehouse and
  the source's schema or dataset held a table of one of those names. To see it, compare the file
  names under `models/` of the generated dbt project with the tables of the source's schema. Do not
  run dbt in a project where one is the same: forge the model again and generate the project into an
  empty folder. `--overwrite` leaves the old model files in place, and dbt still builds them.
  `fluid apply` is not concerned, because it builds only the model `main`, which such a project
  does not have.
- A contract you already have does not change. One of these techniques that is forged again has
  other table names. If you had filled in names by hand, write them in again.
- `packaging.pool` bears the name of the source's database and schema. Write the name your
  platform team uses for it, if there is one.
- On Snowflake such a contract sets no object tags, because a product creates its tags in a schema
  of its own, and here it has none.
- The forge knows the tables it was given. If a BigQuery dataset holds another table of a new
  one's name, the first `fluid apply` takes it over; Snowflake and AWS stop there and ask for
  `--adopt-tables`. On Databricks the first apply takes over a schema that has the product's name
  already, and a table in it of a new one's name.
