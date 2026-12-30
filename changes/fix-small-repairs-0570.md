### Known issues

- The known issues of 0.56.0 hold here too, except the two about DuckDB and Meltano builds that keep
  only the rows of the last run.
- **A contract that `fluid forge data-model` wrote holds `SELECT 1 AS placeholder` as the SQL of its
  build.** `fluid apply` runs it like any SQL: a target that held rows then holds one row, and the run
  ends with exit 0. `fluid validate` does not warn. 0.56.0 does this too. Write the SQL before the
  first `fluid apply`, above all when you forge again over a product that is in use.
- **Only a DuckDB build checks the gates under `properties.quality.gates`.** A build with another
  engine, such as dlt or Meltano, stores every record, and neither `fluid validate` nor the run says
  so. 0.56.0 does this too. Check the loaded table with rules under `contract.dq.rules` and
  `fluid test`.
- **`fluid generate dbt-tests` reads a list of allowed values with `|` between them as one value,**
  such as `GOOD | SUSPECT`, so the dbt test fails for every row. `fluid test` splits it. Write the
  list with commas. For a `valid_values` rule that names no `values`, the command writes a test that
  dbt does not find: name the values in the rule. 0.56.0 does both too.
- Some commands still go on with a contract of a known version that does not pass its schema, such as
  `fluid publish`, `fluid verify`, `fluid policy compile` and the generators. Run `fluid validate`
  before them, as `fluid ship` does.
