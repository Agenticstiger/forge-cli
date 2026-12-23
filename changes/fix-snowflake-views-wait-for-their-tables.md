### Fixed

- **A Snowflake view the module makes waits for the tables its body reads.** OpenTofu could
  create the view before its table, and Snowflake refused it ("object does not exist or not
  authorized"). Each view of the module (an expose view with a body, or one of `views[]`, as
  `fluid generate iac` writes them) now depends on the tables and views of the module its body
  reads, read with sqlglot and resolved as Snowflake resolves names; a body that cannot be read
  that way (`IDENTIFIER()`, a table function) waits for every table.
- **A grant on a Snowflake view over a governed table waits for the table's policies.** Each
  grant on a view that reads a table with a column mask or a row filter (directly, or through
  another view of the module) depends on that table and its mask applications, so an apply makes
  the grant after them.
