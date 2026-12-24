### Fixed

- **A changed column description reaches a Snowflake table that already exists.** The column's
  comment was written only when the table was created. `fluid apply` now compares the comments
  with the contract's descriptions and writes the ones that differ, one `ALTER TABLE` per table,
  including after a build that recreated a table. `fluid plan --tofu`, the dry run and
  `fluid diff` name the columns (a plain `fluid plan` does not). The first apply after the upgrade also overwrites comments edited by hand in
  Snowflake on columns the contract describes. A column with no description keeps its comment, so
  removing a description does not remove it. The apply's role needs `OWNERSHIP` of the table;
  without it the apply warns and goes on. With dbt `persist_docs`, the contract's description wins,
  and where the two texts differ every run sets them again.
