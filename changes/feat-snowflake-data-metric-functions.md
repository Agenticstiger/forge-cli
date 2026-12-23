### Added

- **Snowflake quality rules run as data metric functions.** On a plain Snowflake table,
  `fluid apply` attaches each `contract.dq.rules` entry that a Snowflake system data metric
  function measures the way `fluid test` judges it, with an expectation, so Snowflake checks
  the table itself: `completeness` as `NULL_COUNT` or `NULL_PERCENT`, `uniqueness` as
  `DUPLICATE_PERCENT` (one column) or `DUPLICATE_COUNT` (a key of required columns),
  `valid_values` with listed values as `ACCEPTED_VALUES` (these three on a DATE, FLOAT, NUMBER,
  TIMESTAMP_LTZ, TIMESTAMP_NTZ, TIMESTAMP_TZ or VARCHAR column), and `freshness` with a window as
  `FRESHNESS` on a DATE, TIMESTAMP_LTZ or TIMESTAMP_TZ column. A freshness rule that names no
  column, which `fluid test` does not run, checks the table's last change. `fluid plan --tofu`
  names every rule no data metric function measures, such as freshness on a TIMESTAMP_NTZ column
  or completeness on a BOOLEAN column; it still runs as a dbt test and in `fluid test`. A build
  that creates the table again (a dbt `table` model, transient or not) drops them, and the apply
  after the build puts them back.
- **When they run.** A table is checked on every change (`TRIGGER_ON_CHANGES`) unless it has
  a `DATA_METRIC_SCHEDULE` of its own, which is kept. Snowflake runs the checks as serverless
  compute, billed to the account, and `fluid plan --tofu` says so.
- **`fluid verify` reads them.** A `data_metric_functions` dimension fails when an
  association the rules ask for is missing, suspended, or holds other values or conditions
  than the contract, and warns on an expectation the data violates now. A rule that names a
  variable not set where verify runs is not checked, with a warning naming the variable.

### Upgrade notes

- A Snowflake table whose `contract.dq.rules` hold a rule a data metric function measures
  gets data metric functions on the first `fluid apply` after the upgrade, and Snowflake bills
  their serverless runs to the account. Set `contract.dq.monitoring.enabled: false` on the
  expose to attach none.
- They need Enterprise Edition. The role that runs `fluid apply` must own the table, and the
  table's owner role needs `EXECUTE DATA METRIC FUNCTION ON ACCOUNT` to run them. A build that
  creates the table again leaves it owned by the role the build ran as, so run the build and
  `fluid apply` as one role.

### Known issues

- An empty table, or a freshness column with no value, violates none of these expectations,
  where `fluid test` fails the rule: Snowflake takes no condition on a NULL value.
- Views and Iceberg tables get none: Snowflake refuses a schedule on change for a view.
- Snowflake measures freshness when the table changes, so a table that stops changing is
  caught by `fluid verify`, which evaluates the expectations when it runs, or by a timed
  `DATA_METRIC_SCHEDULE` set on the table.
- A key over required columns counts a NULL as a value: a table that holds one there, against
  the contract, violates the expectation where `fluid test` passes.
- A rule is attached by the column type the contract declares: a build that writes the column as
  a type the function does not take fails the apply after the build, at that step.
- A data metric function that something else attaches to the same columns after a build
  creates the table again, and before the next `fluid apply`, is replaced by the module's.
- The contract cannot set the schedule: `contract.dq.monitoring.window` is not read as one.
  Set `DATA_METRIC_SCHEDULE` on the table by hand; `fluid apply` keeps it.
- An association dropped by hand comes back when the table is next created, or with
  `tofu apply -replace` on its step, not on a plain `fluid apply`. `fluid verify` reports it.
- A changed table comment, or another in-place change to the table, replaces the
  associations once on that apply.
- A rule that is attached as a data metric function, over a new column of a table that already
  exists, stops `fluid apply` at its step when both are declared in one change: the module is
  applied before the build adds the column. The build does not run, and later runs stop the same
  way; the functions attached before stay. To go on, take the rule out, keep the column, and
  apply with the build (`fluid apply --mode amend-and-build`), then add the rule and apply again.
  To avoid the stop, declare the column alone, apply with the build, and add the rule in a second
  change.
- On an edition without data metric functions the apply fails with Snowflake's own message.
- A rule that names a variable `fluid apply` does not fill in (one named like a credential) is
  not attached, and `fluid plan --tofu` says so.
