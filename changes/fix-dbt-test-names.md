### Fixed

- **Two different tests of one generated `schema.yml` never share a name.** dbt names a test
  after its model and arguments and writes `>= -90` and `<= 90` alike: it calls both bounds of a
  `latitude` column `dbt_utils_expression_is_true_readings_latitude___90`. With `store_failures`
  on, which the analytics template sets, `dbt parse` refuses a project that holds one name twice.
  Now `fluid generate dbt-tests` and the dbt project `fluid` generates give the second test a
  `name:` of its own.

### Upgrade notes

- A dbt test is renamed only when another test in the same `schema.yml` has its name. Names under
  64 characters are compared without case, because DuckDB and Snowflake keep one table for both.
  This affects bounds that differ in the operator or the sign (`>= -90` and `<= 90`), value lists
  that differ in case, punctuation, non-Latin letters or how they are split, and tests of two
  models whose names join alike (`orders.items_id` and `orders_items.id`). The first test keeps
  its name. The later one's name now ends in a short hash, and so does the table of its stored
  failures. Every other name stays as it is.
