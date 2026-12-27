### Fixed

- **A dbt model whose SQL is not written yet no longer replaces a table that exists.** `fluid
  generate transformation` writes a placeholder for each table the contract says nothing about. dbt
  built it as a table: a `dbt run`, or a `fluid apply` that builds the model, replaced the rows that
  were there with rows of NULLs or with none. BigQuery and Databricks could lose the table
  altogether, because dbt drops some tables and every view there before it runs the SQL. The
  placeholder asks first now, and stops with one sentence when its table holds a row or is no table.
  It selects no row itself, in SQL that every adapter takes. The view `stg_<id>` of a consumed
  product asks the same before it takes the place of a table. See the upgrade notes: **a project
  that lies on your disk already does not have this check.**
- The role dbt runs with may not see every row, because a row access policy or a row filter hides
  them. So the check asks the warehouse as well: BigQuery and Snowflake for their own count of the
  rows, Redshift too where the role may read `SVV_TABLE_INFO`, Databricks for a row filter on the
  table. It is one more reason to stop, and no proof that a table is empty: run dbt as a role that
  sees the rows. On Databricks a table with a row filter is never filled by a placeholder. A new
  contract with a row filter has its table and the filter before dbt runs for the first time, so
  that model stops until its SQL is written.
- **`fluid generate transformation` refuses a model that would build the table it was forged from.**
  A `flat` contract of `fluid forge data-model from-source` describes the source tables themselves,
  and its dbt project had a model for each, in the source's own schema. Give the exposes a schema of
  the product's own in `binding.location`, or leave the dbt project away. A model whose SQL you
  wrote in the contract is not refused.
- The command names the models that have no SQL yet, and dbt says it for each of them in every run.
  It names apart the models of a data vault or a star forged from DDL that select from their source
  table: they are empty only where that table does not exist, and dbt says it only then. **A stage
  without SQL is built empty now.** With `dependsOn` it copied the rows of the stage before it,
  without `dependsOn` it failed in dbt. In a new environment nothing stops, and the models after
  such a stage are empty too. If you want the copy, write it: `select * from {{ ref('...') }}`.
- The command names every generated model in the folder that it did not write this time. dbt still
  builds such a file. None is deleted.
- A Snowflake model that forge pins to its declared table can have Jinja in its SQL again. A check
  of its name ran while dbt parsed the project, before the name was known.

### Upgrade notes

- **If dbt has replaced a table of yours, get it back first, and run nothing before that.** How is
  below.
- **Do not run dbt in a project that an earlier version generated while it has a model without its
  own SQL.** You see it in the model file: a line with `TODO`, or `cast(null as ...)` for each
  column, or only `select 1`. Generate the project again into an empty folder, or write the SQL
  first. After a `flat` forge from a warehouse, do not run the project at all.
- You are concerned if dbt ran in such a project, by hand or through `fluid apply`. The table has
  rows whose columns are all NULL then, or a copy of the rows of another model, or a single row with
  the value 1, or no row, or it is a view, or it is gone.
- To get a table back, look at what your warehouse kept, soon:
  - Snowflake keeps a replaced table in Time Travel, for 1 day unless you set another time: `SHOW
    TABLES HISTORY`, then `ALTER TABLE books RENAME TO books_new`, then `UNDROP TABLE books`. Every
    run replaced the table once more. If the table you get back is a placeholder too, give it
    another name and repeat the `UNDROP`. For a view in its place, it is `ALTER VIEW`.
  - BigQuery keeps what a table held for seven days unless the dataset says otherwise: `SELECT *
    FROM books FOR SYSTEM_TIME AS OF <a time before the run>`. A table that is gone comes back with
    `bq cp dataset.books@<milliseconds> dataset.books_back`.
  - On Databricks and Redshift, ask who runs the warehouse for its history or its last snapshot.
- A table that a placeholder of an earlier version built can hold such rows, and the new check stops
  there. When you are sure that it holds nothing you need, drop it once.
