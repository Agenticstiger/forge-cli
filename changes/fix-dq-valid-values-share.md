### Fixed

- **A `valid_values` rule now uses its threshold.** With `>=` or `>` and a number from 0 to
  below 1, `fluid test` passes when that share of the rows with a value holds an allowed
  value, and the message of a failure names both numbers. Without such a threshold every
  value has to be allowed, as before. A threshold of 0 with `>=` is such a case: every column
  would meet it, so it is not read as a share. Nothing has to be changed in a contract.
- **Allowed values can come from the column's type.** A rule that lists no values takes
  them from a type such as `enum('bike','car')`, when the column has no `enum`, `regex` or
  `range` validation rule and no `labels.references`.
  The SodaCL export and the Databricks dbt job check such a rule too; the Snowflake data
  metric functions do not read the type.
- **Exports of a `valid_values` rule with a threshold below 1.**
  - `fluid generate dbt-tests` and the dbt engine write `fluid_accepted_share`, a test with its
    own macro, in place of `accepted_values`, and `fluid import dbt` reads it back. When
    `dbt-tests` finds no macro folder, the rule keeps `accepted_values`, which allows no other
    value, and a warning says so (`--macros-dir` names a folder).
  - The SodaCL export bounds `invalid_percent`. Soda counts over all rows and rounds the
    percentage to two decimals, so the check is never stricter than the rule; it is looser
    when values are missing, and otherwise by less than 0.01 percentage points.
  - The ODCS export leaves the rule out and says why.
  - The Snowflake data metric functions leave the rule out and say why, so the next
    `fluid apply` drops the one an earlier apply attached.
  - A managed Flink stream judges each record by itself and does not read the threshold, as
    before.
- **A column of type `enum(...)` no longer fails the schema check of `fluid test`.** It is
  compared as a string, which is how it is created.
