### Added

- **Snowflake tables keep the Time Travel retention the contract declares.**
  `exposes[].binding.properties.data_retention_time_in_days`, a whole number of days from 0 to
  90, is written on the table `fluid apply` creates (`snowflake_table`, or the Iceberg table in
  Snowflake's catalog), and a changed value is updated in place. A table that never declared it
  keeps the retention its schema gives it, as before; removing the property later leaves the
  table at the last value set, it does not reset it. `fluid validate` refuses a value that is no
  whole number of days from 0 to 90 (a boolean, a decimal number, text, a placeholder), and the
  property on a view or on an Iceberg table in a Glue or REST catalog, which the module does not
  create. `fluid verify` reports a `time_travel` dimension: the `retention_time` of `SHOW TABLES`
  against the declared days, and why a transient table cannot hold more than 1 day. Time Travel
  keeps changed and deleted rows recoverable for that many days; it deletes no live rows.

### Changed

- **A Snowflake table that keeps more than a day of Time Travel and that is transient keeps its
  own retention until a build makes it permanent.** A transient table keeps 1 day at most, and
  Snowflake refuses more on one, so `fluid apply` stopped before the build on every run for a
  table a dbt `table` model had built (dbt builds such a model transient unless it sets
  `transient: false`). The module now reads the table's kind (one `SHOW TABLES` per such table)
  and writes 1 day on a transient table, the most it keeps, and `fluid plan --tofu` says so for
  each such table with the way on. The module applied after a build that made the table permanent
  sets the declared days, in the same `fluid apply --mode amend-and-build`.
- **A dbt project that `fluid generate transformation` writes builds a table that keeps more
  than a day of Time Travel as a permanent table** (`transient: false` on the model it points
  at the declared table). A build that recreates the table with CREATE OR REPLACE resets its
  retention to the schema's; the module applied again after the build sets it back, and the
  line printed before that apply says so.
- **`fluid plan --tofu` says what such a table costs and reaches.** Each rebuild keeps the replaced
  table for the declared days plus 7 days of Fail-safe, which Snowflake bills as storage, and
  `AT` or `BEFORE` reach back only to the last rebuild; an earlier version comes back by renaming
  the table, then `UNDROP TABLE`.
- **A `tofu apply` that Snowflake refuses for a table's retention says why.** More than 1 day
  needs Enterprise Edition or higher; the failure names the table and the way on. A table that
  exists but that the role `fluid apply` runs as cannot see (003041) gets a hint naming it, with
  how to find the role that owns it. Each failed object gets at most one hint, and nothing else
  in the failure output changes.
- **A data metric function step that fails on `tofu apply` says why.** When something else
  attached the same function to the same columns, the role `fluid apply` runs as does not own
  the table, or the column's type is not one Snowflake's FRESHNESS takes, the failure names the
  step and the way on.

### Upgrade notes

- `binding.properties.data_retention_time_in_days` was refused since 0.51.0 and is now applied.
  A contract that declares it on a table that already exists changes that table's retention on
  the next `fluid apply`; `fluid plan --tofu` shows the update first.
- A table that keeps more than a day and that a dbt model rebuilds needs a permanent model:
  add `+transient: false` to the model. A project `fluid generate transformation` wrote before
  this change does not have it: add it by hand. Generating the project again sets it too, but
  only when nobody edited it: `fluid generate transformation --overwrite` replaces the project's
  files, edits included. A permanent table also has Snowflake's 7 days of Fail-safe, which a
  transient table does not, so it costs more storage. Until its build makes it permanent, the
  table keeps 1 day and `fluid plan --tofu` says so.
- The role `fluid apply` runs as must own the tables a build recreates, or inherit the role the
  build runs as. A table owned by a role it neither owns nor inherits cannot be read by the
  module, so the whole module fails on it (its grants, masks and tags too, not only its
  retention) with Snowflake's 003041, which the failure explains.
