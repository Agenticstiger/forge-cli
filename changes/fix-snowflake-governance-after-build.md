### Fixed

- **A build that recreates a Snowflake table leaves it governed.** `fluid apply --mode
  amend-and-build` and `replace-and-build` apply the Snowflake module again after a build that
  ran on Snowflake: a dbt model (a `table`, or an `incremental` one under a full refresh) or
  inline SQL that runs `CREATE OR REPLACE TABLE`. Snowflake drops a replaced table's grants,
  column masking policies, row access policy and tags; the second apply attaches them again,
  and a table nothing replaced plans `+0 ~0 -0`. The data-loss gate stays on for this apply: a
  table the build recreated in a shape the module would replace is refused with the fix, and
  `--allow-data-loss` does not apply to it. Between the build and the second apply the table is
  readable without them, since Snowflake commits each DDL statement on its own.

### Security

- **A grant on a governed Snowflake table waits for its masks.** On every apply, the first
  included, a table's grants are attached after its column masking policies and removed before
  them. A mask that fails to attach now leaves the grant unapplied: a failed mask no longer
  leaves readers on an unmasked column.

### Upgrade notes

- The 0.51.0 note to run `fluid apply` again after a build that replaces a Snowflake table no
  longer applies to `fluid apply --mode amend-and-build` or `replace-and-build`, which now do it
  themselves. A build run another way (a dbt job your scheduler runs) still needs a
  `fluid apply` after it, and a module written by `fluid generate iac` a `tofu apply`.
