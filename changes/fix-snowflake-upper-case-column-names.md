### Changed

- **The Snowflake module writes a plain column name in upper case, as a build does.** A
  build that creates a table without quoting its names (dbt, plain SQL) creates upper case
  columns, while the module wrote the contract's spelling quoted, so `member_email` became a
  lower case column. Every reference made by exact name then broke once a build recreated the
  table: the mask application, the row access policy's `on` list and the column tag
  association. The module now writes a plain identifier (letters, digits, `_` and `$`, not
  starting with a digit) in upper case in the table, the Iceberg table, the masks, the row
  filter and the column tags, so they keep working after a build recreates the table. A name
  with a space, a dot, a symbol or a letter outside ASCII exists only quoted and stays as
  written. The names of the masking policies do not change.
- **A column with a plain lower case name is now tagged.** The previous release left such a
  column (`loan_id`, `Title`) untagged and named it in the plan, because a tag set on the name as
  written would fail the apply that follows a build. The module now writes the upper case name,
  tags the column by it, and the plan no longer lists the column.
- **Two columns of one expose that differ only by case are refused.** `loan_id` and `LOAN_ID`
  are one column in Snowflake, so `fluid validate` and `fluid apply` stop and name both
  spellings: keep one.

### Added

- **A plan guard for a table the module created earlier with lower case columns.** Such a
  table that no build has recreated since cannot take the new names: the apply would stop half
  way, because the row access policy update and the mask attachment name an upper case column
  the table does not have. The module now reads each table it writes that declares a plain
  column not written in upper case, at plan time (a `snowflake_tables` data source with a
  postcondition, so a hand-run `fluid generate iac` and `tofu plan` are stopped too), and
  refuses the plan when the table holds such a column without its upper case form. The refusal prints the exact statements, for example
  `ALTER TABLE "LIBRARY_DB"."CIRC"."LOANS" RENAME COLUMN "book_id" TO "BOOK_ID";`, one per
  column (the target is quoted, so a reserved word such as `account` works). forge never
  renames a column: run them once, then apply again. A rename changes metadata only, and the
  mask, the row access policy and the column tags follow it. `fluid apply` shows the refusal as
  one message that holds the statements (when the guard is the only error of the plan), instead
  of the plan's own error text. The table and its mask attachments wait for the guard, which adds
  nothing to the plan.
- The data source needs the provider's `snowflake_tables_datasource` preview feature, which the
  module's provider block now enables.

### Upgrade notes

- A table the module created earlier with lower case columns, and that no build has recreated
  since, has to have its columns renamed once. The next `fluid apply` stops at plan time and
  prints the statements, for example `ALTER TABLE <table> RENAME COLUMN "book_id" TO "BOOK_ID";`.
  Run them, then apply again.
- A table a build already recreated needs nothing: the guard finds the upper case columns, the
  module forgets the old attachment of each mask (it destroys nothing) and makes the new one on
  the upper case column.
- A row filter over two or more columns declared in lower case is bound to the upper case names
  the module now writes, in the order the provider lists those names. For some names that order
  differs from the one before, and the module then replaces the policy once at the next
  `fluid apply` (the new one is created before the old one is dropped). Check what such a filter
  shows after the upgrade, as for any replaced filter.

### Known issues

- The guard costs one `SHOW TABLES` and one `DESCRIBE` per guarded table at plan time, about
  0.2 to 0.5 s each. A contract whose column names are all upper case, or exist only quoted,
  has no guard and no cost.
- A table or a schema that does not exist yet passes the guard. A database or schema the
  product only references (a pool) that does not exist makes the data source fail the plan with
  the provider's own `object does not exist` message; the plan would fail at the table create
  anyway.
